import base64
import html
import json
import logging
import os
import re
import statistics
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup
from ddgs import DDGS
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("dezcontos")


class DailyRunLogHandler(logging.Handler):
    """Guarda num ficheiro diário (YYYY-MM-DD.log, fuso local) apenas os logs da aplicação."""

    def __init__(
        self,
        log_dir: Path,
        delta_dir: Path | None = None,
        tz=None,
    ) -> None:
        super().__init__(level=logging.INFO)
        self.log_dir = Path(log_dir)
        self.delta_dir = Path(delta_dir) if delta_dir else None
        self.tz = tz or timezone.utc
        self._header_written_days: set[str] = set()
        self.setFormatter(logging.Formatter("%(message)s"))

    def set_timezone(self, tz) -> None:
        if tz is not None:
            self.tz = tz

    def _append_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            dt = datetime.fromtimestamp(record.created, tz=self.tz)
            day_str = dt.strftime("%Y-%m-%d")
            time_str = dt.strftime("%H:%M:%S")
            line = f"{time_str} | {record.levelname} | {msg}\n"

            header = ""
            if day_str not in self._header_written_days:
                self._header_written_days.add(day_str)
                run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
                run_tag = f" (#{run_id})" if run_id else ""
                tz_abbr = dt.tzname() or ""
                tz_part = f" {tz_abbr}" if tz_abbr else ""
                header = f"===== RUN {day_str} {time_str}{tz_part}{run_tag} =====\n"

            target_main = self.log_dir / f"{day_str}.log"
            prefix_main = "\n" if (header and target_main.exists() and target_main.stat().st_size > 0) else ""
            self._append_text(target_main, f"{prefix_main}{header}{line}")

            if self.delta_dir and self.delta_dir.resolve() != self.log_dir.resolve():
                target_delta = self.delta_dir / f"{day_str}.log"
                prefix_delta = "\n" if (header and target_delta.exists() and target_delta.stat().st_size > 0) else ""
                self._append_text(target_delta, f"{prefix_delta}{header}{line}")
        except Exception:
            self.handleError(record)

SEEN_PATH = Path("seen.json")
FILTERS_PATH = Path("filters.json")
MAX_SEEN_IDS = 2000
MAX_FINGERPRINTS = 500
MAX_CHANNEL_HISTORY_KEYS = 1500
MAX_CHANNEL_HISTORY_ENTRIES = 25
DEFAULT_CHANNEL_HISTORY_DAYS = 90
MAX_RECENT_REJECTIONS = 15
MAX_DYNAMIC_EXCLUDES = 100
MAX_WATCHLIST_ITEMS = 50

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
SAMBANOVA_API_KEY = os.environ.get("SAMBANOVA_API_KEY", "").strip()
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "").strip()
REQUESTY_API_KEY = os.environ.get("REQUESTY_API_KEY", "").strip()
TINYSEARCH_API_KEY = os.environ.get("TINYSEARCH_API_KEY", "").strip()
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()
EXA_API_KEY = os.environ.get("EXA_API_KEY", "").strip()
SERPAPI_API_KEY = os.environ.get("SERPAPI_API_KEY", "").strip()
APIFY_API_TOKEN = os.environ.get("APIFY_API_TOKEN", "").strip()
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
TELEGRAM_ADMIN_USER_ID = os.environ.get("TELEGRAM_ADMIN_USER_ID", "").strip()
TEST_NOTIFY = os.environ.get("TEST_NOTIFY", "false").lower() == "true"
DAILY_LOG_DIR = os.environ.get("DAILY_LOG_DIR", "").strip()
DAILY_LOG_DELTA_DIR = os.environ.get("DAILY_LOG_DELTA_DIR", "").strip()
MAX_TG_DOCUMENT_BYTES = 45 * 1024 * 1024

ASIN_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|d|amz)/([A-Z0-9]{10})(?:[/?#]|$)",
    re.IGNORECASE,
)
AMAZON_ES_URL_RE = re.compile(
    r"https?://(?:www\.)?amazon\.es/(?:[^\"'\s<>]*/)?(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:[/?#\"'\s<>]|$)",
    re.IGNORECASE,
)
AMAZON_SHORT_URL_RE = re.compile(
    r"https?://(?:amzn\.eu|amzn\.to)/[A-Za-z0-9/_-]+",
    re.IGNORECASE,
)
META_REFRESH_RE = re.compile(
    r"content=[\"']\s*\d+\s*;\s*url=([^\"']+)",
    re.IGNORECASE,
)
JS_REDIRECT_RE = re.compile(
    r"(?:window\.location(?:\.href)?|location\.href|location\.replace)\s*(?:=|\()\s*[\"'](https?://[^\"']+)[\"']",
    re.IGNORECASE,
)
SHORTENER_DOMAINS = (
    "chollo.to",
    "chollometro.com",
    "portugalgeek.",
    "dezcontos.pt",
    "descontosainanas.",
    "boacena.pt",
    "querespoupar.com",
    "osegredodapoupanca.",
    "sh.ort.pt",
    "link.amazon",
    "amzlinks.",
    "amzn.to",
    "amzn.eu",
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "cutt.ly",
    "rb.gy",
)
PRICE_RE = re.compile(r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)", re.IGNORECASE)
TEMP_VOTE_RE = re.compile(r"\b\d{1,5}\s*[°º](?![A-Za-z])")
SEARCH_OP_RE = re.compile(r"\b(?:site|inurl|intitle|filetype):[^\s]+", re.IGNORECASE)
BARE_SITE_RE = re.compile(r"\bsite\b", re.IGNORECASE)
SEARCH_BOOL_RE = re.compile(r"(?<=\s)(?:OR|AND)(?=\s)")
ASIN_TOKEN_RE = re.compile(r"\bB0[A-Z0-9]{8}\b")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
HASHTAG_RE = re.compile(r"#\S+")
PAREN_PROMO_RE = re.compile(
    r"\([^)]*(?:€|eur\b|%|antes|pvpr|pvp|cup[aã]o|cup[óo]n|m[ií]nimo|desconto|descuento|poupe|ahorra|env[ií]o|cancel[áa]vel|cancelable|subscreva|recurrente|suscr[ií]bete)[^)]*\)",
    re.IGNORECASE,
)
PRICE_PHRASE_RE = re.compile(
    r"(?:\b(?:agora|ahora|antes|pvpr|pvp|pre[çc]o|precio|desde|por|s[óo]lo|s[óo]|apenas|de)\s*[:\-]?\s*)?"
    r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)",
    re.IGNORECASE,
)
PCT_RE = re.compile(r"[-–—]?\s*\d+(?:[.,]\d+)?\s*%")
PROMO_BOILERPLATE_RE = re.compile(
    r"\b(?:"
    r"(?:(?:novo|nuevo)\s+)?(?:pre[çc]o|precio)\s+m[ií]nimo\s+hist[óo]rico|"
    r"(?:(?:novo|nuevo)\s+)?m[ií]nimo\s+hist[óo]rico|"
    r"(?:novo|nuevo|pre[çc]o|precio)\s+m[ií]nimo|"
    r"vuelve\s+al\s+m[ií]nimo|"
    r"alerta\s+de\s+(?:pre[çc]o|precio|achado|promo(?:[çc][ãa]o)?)|"
    r"erro(?:r)?\s+de\s+(?:pre[çc]o|precio)|"
    r"baixa\s+de\s+pre[çc]o|bajada\s+de\s+precio|"
    r"(?:bom|grande|super|brutal|excelente|[oó]pt?imo)\s+pre[çc]o|"
    r"(?:buen|gran|super|brutal|excelente|[oó]ptimo)\s+precio|"
    r"flash\s+sale|oferta\s+flash|super\s+desconto|grande\s+descida|mega\s+descida|praticamente\s+ao|sai\s+cavalinho|best\s+seller|"
    r"desconto\s+direto|mega\s+desconto|chollazo|preciazo|ofert[óo]n|bajad[óo]n|"
    r"exclusivo\s+com\s+cup[ãa]o|aplica(?:r)?\s+(?:o\s+|el\s+)?cup(?:[ãa]o|[óo]n)|"
    r"usa(?:r)?\s+(?:o\s+|el\s+)?cup(?:[ãa]o|[óo]n)|"
    r"(?:com|con)\s+cup(?:[ãa]o|[óo]n)|c[óo]digo\s+(?:de\s+desconto|de\s+descuento|promocional)|"
    r"poupa\s+na\s+2[ªa.]?\s+unidade|leva\s+\d+\s*,?\s*paga\s+\d+|"
    r"(?:seleciona(?:r)?|selecciona(?:r)?|ativa(?:r)?|activa(?:r)?|marca(?:r)?)\s+(?:a\s+op[çc][ãa]o\s+|la\s+opci[óo]n\s+|a\s+caixa\s+|la\s+casilla\s+|o\s+|el\s+)?[\"'«“]?(?:subscreva\s+e\s+poupe|compra\s+recurrente|suscr[ií]bete\s+y\s+ahorra|cup[ãa]o|cup[óo]n)[\"'»”]?|"
    r"subscreva\s+e\s+poupe|compra\s+recurrente|suscr[ií]bete\s+y\s+ahorra|"
    r"cancel[áa]vel(?:\s+a\s+qualquer\s+(?:altura|momento)|\s+ap[óo]s\s+(?:o\s+)?envio|\s+quando\s+quiseres)?|"
    r"cancelable(?:\s+en\s+cualquier\s+momento|\s+tras\s+el\s+env[ií]o|\s+cuando\s+quieras)?|"
    r"(?:podes|pode|puedes|puede)\s+cancelar(?:\s+(?:a\s+qualquer\s+(?:altura|momento)|ap[óo]s\s+(?:o\s+)?envio|en\s+cualquier\s+momento|cuando\s+quieras))?|"
    r"vendido\s+y\s+enviado\s+por\s+amazon|"
    r"de\s+(?:desconto|descuento)|em\s+promo[çc][ãa]o|imperd[íi]vel|oportunidade|destaque|top\s+vendas|"
    r"achado\s+do\s+dia|chollo|env[ií]o\s+(?:gr[áa]tis|prime)|portes\s+gr[áa]tis|"
    r"(?:na|no|em|en)\s+(?:amazon(?:\.es)?|worten|fnac|pcdiga|radio\s*popular|el\s+corte\s+ingl[êe]s|mediamarkt)|"
    r"ver\s+(?:oferta|promo[çc][ãa]o|chollo)|ir\s+al\s+chollo|comprar\s+aqui|link\s+direto|"
    r"descobre\s+mais\s+promos.*"
    r")\b",
    re.IGNORECASE,
)
PROMO_ONLY_LINE_RE = re.compile(
    r"^(?:agora|ahora|antes|pvpr|pvp|pre[çc]o|precio|cup[ãa]o|cup[óo]n|c[óo]digo|link|comprar|"
    r"m[ií]nimo|hist[óo]rico|bug|erro|error|promo[çc][ãa]o|oferta|ofert[óo]n|chollo|chollazo|"
    r"preciazo|desconto|descuento|s[óo]|s[óo]lo|apenas|corre|aproveita|aprovecha|"
    r"ahorra|ahorro|ahorrar|poupa|poupe|poupar|rebaja|rebajado|rebajas|"
    r"seleciona|selecciona|cancel[áa]vel|cancelable|"
    r"brutal|bomba|pechincha|ganga|imperd[íi]vel|imperdible|oportunidade|oportunidad|"
    r"excelente|[oó]pt?im[oa]|fant[aá]stic[oa]|magn[ií]fic[oa]|liquida[çc][ãa]o|liquidaci[óo]n|"
    r"espetacular|espectacular|incr[íi]vel|incre[íi]ble|urgente|"
    r"compensa|watchlist|imperd[íi]vel|unidade|unidades|prime|amazon|worten|fnac|pcdiga)$",
    re.IGNORECASE,
)
INFO_NOTICE_LINE_RE = re.compile(
    r"(?:^\s*(?:ℹ\ufe0f?|⚠️?|💡|📌|📢|🔄|nota\s*:|aviso\s*:|aten[çc][ãa]o\s*:|atenci[óo]n\s*:|dica\s*:|info\s*:))|"
    r"(?:\b(?:atualiza|actualiza|muda|cambia|aplica(?:do|r)?|aparece|mostra|reflete|calcula)\b.{0,30}\b(?:checkout|carrinho|cesto|carrito|cesta|finalizar|pagamento|pago)\b)|"
    r"(?:\b(?:no|ao|en\s+el|al)\s+(?:checkout|carrinho|cesto|carrito|finalizar\s+a\s+compra|tramitar\s+el\s+pedido)\b)|"
    r"(?:\b(?:seleciona|selecciona|ativa|activa|marca)\b.{0,30}\b(?:subscreva\s+e\s+poupe|compra\s+recurrente|suscr[ií]bete\s+y\s+ahorra|cup[ãa]o|cup[óo]n|caixa|casilla)\b)|"
    r"(?:\b(?:cancel[áa]vel|cancelable)\s+(?:a\s+qualquer|ap[óo]s|en\s+cualquier|tras|cuando)\b)|"
    r"(?:^\s*(?:[^\w\s]*\s*)?(?:adiciona(?:r)?|a[ñn]ad(?:e|ir)|coloca(?:r)?|mete(?:r)?|junta(?:r)?|leva(?:r)?|lleva(?:r)?|compra(?:r)?)\s+\d+\s*(?:x\b|packs?|unidades?|uds?\.?|un\.?|embalagens?|caixas?|cajas?|artigos?|produtos?)\b.{0,35}$)|"
    r"(?:\b(?:vendido\s+e\s+enviado|envio\s+gr[áa]tis\s+a\s+partir|portes\s+gr[áa]tis\s+a\s+partir|clica\s+no\s+link|segue-nos|siga-nos|descobre\s+mais\s+promos)\b)",
    re.IGNORECASE,
)
BOT_ALERT_PREFIX_RE = re.compile(
    r"^\s*(?:🔥|✅|❌|⚠️?|🎯)?\s*(?:IMPERD[ÍI]VEL|COMPENSA|NÃO\s+COMPENSA|NAO\s+COMPENSA|SEM\s+EVID[ÊE]NCIA\s+SUFICIENTE|1\s+FONTE(?:\s*\([^)]*\))?|WATCHLIST(?:\s*\([^)]*\))?)\s*[—–\-:]\s*",
    re.IGNORECASE,
)
BOT_META_LINE_RE = re.compile(
    r"^\s*(?:Promo|Pre[çc]o|Origem|Refer[êe]ncias|Lojas\s+pesquisadas|Hist[óo]rico\s+canais|"
    r"Mais\s+barato\s+na\s+Amazon\s+EU|"
    r"Qualidade/pre[çc]o|Publica[çc][ãa]o\s+original|Pesquisa|Artigo\s+identificado|"
    r"Mesmo\s+artigo\s+mais\s+barato|Na\s+Vinted|Alternativa\(s\)\s+recomendada\(s\))\s*:",
    re.IGNORECASE,
)
SINGLE_UNIT_PAREN_RE = re.compile(
    r"\(\s*1\s*(?:unidade|un\.?|ud\.?|pe[çc]a|pieza)\s*\)",
    re.IGNORECASE,
)
UNIT_PRICE_TEASER_RE = re.compile(
    r"(?:\b(?:fica(?:ndo)?|sai|sale|te\s+sale|queda|custa|cuesta)\s+(?:por|a)\s+(?:apenas\s+|s[óo]\s+|s[óo]lo\s+|menos\s+de\s+)?"
    r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)"
    r"(?:\s*(?:cada|por|o|a|el|la|/)\s*[\wÀ-ÿ.]+){0,3})|"
    r"(?:(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)\s*(?:cada|por|/)\s*"
    r"(?:pacote|paquete|unidade|unidad|un\.?|c[áa]psula|dose|dosis|lavagem|lavado|rolo|rollo|"
    r"garrafa|botella|lata|frasco|embalagem|envase|saqueta|sobre|toalhita|toallita|fralda|pa[ñn]al|"
    r"par|pe[çc]a|pieza|litro|kg|kilo|um|uma|uno|una)s?\b)|"
    r"(?:^\s*cada\s+(?:pacote|paquete|unidade|unidad|un\.?|c[áa]psula|dose|rolo|rollo|garrafa|botella|lata|toalhita|toallita|fralda|pa[ñn]al)\s+"
    r"(?:fica|sai|sale|a|por)\s+(?:por\s+|a\s+)?(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b))",
    re.IGNORECASE,
)
AVAILABILITY_NOTICE_RE = re.compile(
    r"(?:"
    r"\b(?:dispon[ií]ve(?:l|is)|disponibles?|em\s+stock|en\s+stock)\s+(?:em|en|n[ao]s?)\s+"
    r"(?:v[áa]ri[oa]s?|diferentes|m[úu]ltipl[oa]s?|tod[oa]s(?:\s+[oa]s)?|outr[oa]s?|otr[oa]s?|alguns|algunas|duas|dois|dos|tr[êe]s|tres|amb[oa]s|\d+)\b|"
    r"^\s*(?:[^\w\s]*\s*)?(?:v[áa]ri[oa]s?|diferentes|m[úu]ltipl[oa]s?|outr[oa]s?|otr[oa]s?|n[ao]s?\s+(?:duas|dois|dos|tr[êe]s|tres|\d+))\s+"
    r"(?:cores|colores|tamanhos|tallas|modelos|sabores|formatos|op[çc][õo]es|opciones)\b"
    r")",
    re.IGNORECASE,
)
AVAILABILITY_NOISE_WORDS = frozenset(
    {
        "disponivel", "disponiveis", "disponible", "disponibles", "stock",
        "varios", "varias", "diferentes", "multiplos", "multiplas", "todos", "todas",
        "outros", "outras", "otros", "otras", "alguns", "algumas", "algunos", "algunas",
        "duas", "dois", "dos", "tres", "ambos", "ambas",
        "cor", "cores", "color", "colores", "tamanho", "tamanhos", "talla", "tallas",
        "modelo", "modelos", "sabor", "sabores", "formato", "formatos", "opcao", "opcoes",
        "opcion", "opciones", "e", "y", "em", "en", "na", "no", "nas", "nos", "os", "as", "o", "a",
    }
)
CLICKBAIT_TEASER_RE = re.compile(
    r"(?:"
    r"\b(?:ele|ela|eles|elas|tu|voc[êe]|vais|vai|v[aã]o|te\s+va\s+a|le\s+va\s+a|les\s+va\s+a)\s+"
    r"(?:vai\s+|vais\s+|v[aã]o\s+)?(?:adorar|amar|encantar|flipar|alucinar|gostar|surpreender|querer)\b|"
    r"\b(?:n[ãa]o|no)\s+(?:vais|vai|podes|pode|puedes|puede|deixes|dejes|percas|pierdas)\s+"
    r"(?:acreditar|perder|deixar|escapar|passar|creer|querer\s+perder)\b|"
    r"\b(?:presente|prenda|regalo)\s+(?:(?:perfeit[oa]|ideal|top|brutal|incr[íi]vel)(?:\s+(?:de\s+natal|para\s+(?:ela|ele|o\s+natal|oferecer|dar)))?|de\s+natal|para\s+(?:ela|ele|o\s+natal|oferecer|dar))\b|"
    r"\b(?:ideal|perfeit[oa])\s+para\s+(?:oferecer|dar|o\s+natal|ela|ele|presentear)\b|"
    r"\b(?:chega|entrega(?:do)?)\s+a\s+tempo\s+(?:do|para\s+o)\s+natal\b|"
    r"\bllega\s+a\s+tiempo\s+(?:para|de)\s+(?:la\s+)?navidad\b|"
    r"\b(?:dos\s+[úu]ltimos\s+(?:anos|meses|tempos)|de\s+los\s+[úu]ltimos\s+(?:a[ñn]os|meses))\b|"
    r"\b(?:se\s+tivesse|si\s+tuviera)\s+.{1,45}\b(?:custava|costar[ií]a)(?:\s+o\s+dobro|\s+el\s+doble|\s+muito\s+mais|\s+mais)?\b|"
    r"\b(?:corre|corram|voa|vuela|v[aã]o\s+voar|antes\s+que\s+esgote|antes\s+que\s+acabe|enquanto\s+h[áa]\s+stock|"
    r"[úu]ltimas?\s+(?:unidades?|horas?)|s[óo]\s+hoje|solo\s+hoy)\b|"
    r"\b(?:pre[çc]o\s+(?:louco|absurdo|de\s+loucos|incr[íi]vel|imbat[íi]vel)|"
    r"oportunidade\s+[úu]nica|que\s+(?:achado|pre[çc]o|ganga|loucura|descida|queda|baixa|bajada|desconto|chollo|oferta|oportunidade)|"
    r"olha\s+(?:isto|este\s+pre[çc]o)|mira\s+esto|wh+a+t)\b|"
    r"\b(?:d[áa]\s+(?:muito|imenso|tanto|bastante)?\s*jeito|muito\s+[úu]til|vale\s+(?:muito\s+|mesmo\s+)?a\s+pena)\b|"
    r"\b(?:nem\s+precisava(?:\s+muito)?|n[ãa]o\s+(?:deu|d[áa])\s+para\s+resistir|imposs[íi]vel\s+resistir)\b|"
    r"\b(?:est[áa]\s+(?:com\s+(?:um\s+)?)?(?:bruto|brutal|excelente|[oó]pt?imo|super|mega)?\s*(?:desconto|pre[çc]o)|est[áa]\s+(?:mesmo\s+|muito\s+)?barat[oa])\b|"
    r"\b(?:[ée]\s+[oa]\s+(?:de\s+\d+(?:[.,]\d+)?\s*(?:ml|cl|dl|l|g|kg|un\.?)\b|(?:frasco|pack|formato|tamanho|modelo)\s+(?:grande|gigante|familiar|xl|xxl)))\b|"
    r"^\s*(?:[^\w\s]*\s*)?(?:achado|bruto|r[áa]pido|uau|wow|wh+a+t|aten[çc][ãa]o|mega\s+descida|grande\s+descida)[!?:\s—–-]+"
    r")",
    re.IGNORECASE,
)
NON_PROMO_MONEY_RE = re.compile(
    r"(?:"
    r"(?:\d+(?:[.,]\d+)?\s*%\s*\(\s*[-+]?\s*(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)\s*\))"
    r")|"
    r"(?:"
    r"(?:\b(?:poupa(?:s|r|n[çc]a)?|poupe|ahorra(?:s|r)?|economiz[ae]|"
    r"desconto(?:\s+direto|\s+extra|\s+adicional)?(?:\s+de)?|descuento(?:\s+directo|\s+extra|\s+adicional)?(?:\s+de)?|"
    r"cup[ãa]o(?:\s+de)?|cup[óo]n(?:\s+de)?|vale(?:\s+de)?|cashback(?:\s+de)?|reembolso(?:\s+de)?|b[óo]nus(?:\s+de)?|"
    r"extra(?:\s+de)?|adicional(?:\s+de)?|"
    r"menos|baixou|baja(?:da)?(?:\s+de)?|redu[çc][ãa]o(?:\s+de)?|"
    r"portes(?:\s+de)?|env[ií]o(?:\s+de|\s+gr[áa]tis\s+(?:a\s+partir\s+de|acima\s+de|desde))?|"
    r"a\s+partir\s+de|acima\s+de)\s*[:\-]?\s*|(?<![\w€])[-+]\s*)"
    r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)"
    r")|"
    r"(?:"
    r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)\s*"
    r"(?:de\s+)?(?:desconto|descuento|poupan[çc]a|ahorro|cup[ãa]o|cup[óo]n|vale|cashback|reembolso|extra|adicional|portes|env[ií]o|menos)\b"
    r")",
    re.IGNORECASE,
)
INLINE_UNIT_MONEY_RE = re.compile(
    r"(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*|\d[\d.,]*\s*eur\b)\s*"
    r"(?:/|\b(?:por|cada)\b)\s*(?:\d+(?:[.,]\d+)?\s*)?"
    r"(?:ml|cl|dl|l|g|kg|mg|un\.?|ud\.?|uds\.?|unidade|unidad|pacote|paquete|"
    r"c[áa]psula|dose|dosis|lavagem|lavado|rolo|rollo|fralda|pa[ñn]al|toalhita|toallita|"
    r"par|pe[çc]a|pieza|garrafa|botella|lata|frasco|saqueta|sobre)s?\b",
    re.IGNORECASE,
)
REJECTION_JUSTIFICATION_RE = re.compile(
    r"\b(?:"
    r"rejeitad[oa]|descartad[oa]|"
    r"n[ãa]o\s+(?:compensa|vale\s+a\s+pena|justifica|[ée]\s+um|se\s+trata\s+de|representa|cumpre|atinge|h[áa]\s+desconto|foi\s+poss[íi]vel|h[áa]\s+(?:evid[êe]ncia|refer[êe]ncia|dados|hist[óo]rico))|"
    r"em\s+linha\s+com\s+o\s+mercado|ao\s+pre[çc]o\s+normal|sem\s+desconto\s+real|"
    r"abaixo\s+do\s+limiar|desconto\s+(?:real\s+)?(?:insuficiente|reduzido|baixo|irris[óo]rio)|"
    r"marca\s+(?:gen[ée]rica|pr[óo]pria|desconhecida)|dropshipping|"
    r"modelo\s+diferente|vers[ãa]o\s+(?:diferente|superior|inferior)|produto\s+diferente|"
    r"pvpr\s+inflacionad|cup[ãa]o\s+falso|recondicionad|segunda\s+m[ãa]o|esgotad[oa]|"
    r"sem\s+refer[êe]ncia|evid[êe]ncia\s+insuficiente|confian[çc]a\s+baixa|"
    r"carece\s+de|falta(?:m)?\s+(?:de\s+)?(?:evid[êe]ncia|refer[êe]ncia|hist[óo]rico|dados|fontes)|"
    r"incerteza|duvidos[oa]|apenas\s+(?:uma|1)\s+(?:loja|fonte)"
    r")\b",
    re.IGNORECASE,
)
AMAZON_OWN_BRAND_RE = re.compile(
    r"\b(?:amazon\s*basics|amazon\s*essentials|amazon\s*commercial|amazon\s*aware|"
    r"solimo|happy\s*belly|by\s*amazon|eono|marca\s*amazon|amazon\s*brand)\b",
    re.IGNORECASE,
)
DEFAULT_STRONG_SIGNAL_KEYWORDS = ("erro", "error", "bug", "mínimo")
NON_DEAL_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"(?:compra|pedido|encomenda|valor|envio|portes|gasto|importe|cesto|carrinho|sem|sin)\s+(?:de\s+)?minim[oa]s?|"
    r"minim[oa]\s+(?:de\s+(?:compra|pedido|encomenda|envio|portes|gasto|importe|\d)|para\s+(?:envio|portes))|"
    r"(?:sem|sin)\s+erro(?:r)?"
    r")\b",
    re.IGNORECASE,
)
AFFILIATE_REDIRECT_PARAMS = ("ar_su", "ued", "url", "murl", "redirect", "dest", "target", "u", "link")
NON_PRODUCT_URL_SEGMENTS = (
    "/category/",
    "/categoria/",
    "/categorias/",
    "/categories/",
    "/tag/",
    "/tags/",
    "/search/",
)
FP_STOPWORDS = frozenset(
    {
        "de", "da", "do", "das", "dos", "em", "na", "no", "nas", "nos",
        "para", "com", "sem", "por", "uma", "uns", "umas", "que", "mais",
        "ate", "pelo", "pela", "sobre", "entre", "como", "cada", "el",
        "la", "los", "las", "con", "sin", "del", "al", "en", "es", "pt",
        "un", "una", "unos", "unas", "mas", "solo", "prime", "chollometro",
        "the", "and", "for", "with", "from", "amazon", "worten", "fnac",
        "radiopopular", "mediamarkt", "pccomponentes", "decathlon",
    }
)
UNIT_OR_YEAR_RE = re.compile(
    r"^(?:\d+(?:[.,]\d+)?(?:ml|cl|dl|l|g|kg|mg|cm|mm|m|w|v|mah|hz|gb|tb|un|pcs|pack|x|bar|lm|ah)|20[12]\d)$",
    re.IGNORECASE,
)
UNIT_CAPACITY_RE = re.compile(
    r"^(\d+(?:[.,]\d+)?)(ml|cl|dl|l|g|kg|mg|w|mah|hz|gb|tb|un|pcs)$",
    re.IGNORECASE,
)
PACK_TOKEN_RE = re.compile(
    r"^(?:\d+\s*[x×]\s*\d+(?:[.,]\d+)?(?:ml|cl|dl|l|g|kg|mg|un|uds|pcs)?|"
    r"\d+\s*[x×]|"
    r"\d+(?:[.,]\d+)?(?:ml|cl|dl|l|g|kg|mg|un|uds|pcs|pack)|"
    r"packs?|caixas?|cajas?|lotes?|combos?|unidades?|uds?\.?|un\.?|pcs|pe[çc]as?|piezas?)$",
    re.IGNORECASE,
)
PACK_PREFIX_WORDS = frozenset({"pack", "packs", "caixa", "caja", "lote", "combo", "set", "kit"})
CONSUMABLE_UNIT_NOUNS = frozenset(
    {
        "toalhitas", "toallitas", "fraldas", "panales", "capsulas", "doses", "dosis",
        "lavagens", "lavados", "rolos", "rollos", "garrafas", "botellas", "latas",
        "frascos", "saquetas", "sobres", "pacotes", "paquetes", "pastilhas", "pastillas",
        "comprimidos", "unidades", "unidad", "un", "uds", "pcs", "pecas", "piezas",
        "barritas", "sacos", "bolsas", "folhas", "hojas", "pilhas", "pilas",
        "sachets", "pods", "discos", "laminas", "recargas", "recambios",
        "pack", "packs", "ml", "cl", "dl", "l", "g", "kg", "mg",
    }
)
INVALID_STORE_WORDS = (
    "pvpr",
    "pvp",
    "riscado",
    "recomendado",
    "anterior",
    "antes",
    "post",
    "promocional",
    "preco base",
    "evidencia grafica",
    "grafico",
    "imagem",
    "captura",
    "screenshot",
    "telegram",
    "canal",
    "publicacao",
    "anuncio",
)
DEAL_AGGREGATOR_STORE_WORDS = (
    "portugal geek",
    "portugalgeek",
    "dezcontos",
    "descontos bilbicos",
    "chollometro",
    "chollo",
    "chollos",
    "michollo",
    "descontosainanas",
    "ainanas",
    "boacena",
    "querespoupar",
    "queres poupar",
    "osegredodapoupanca",
    "o segredo da poupanca",
    "segredo da poupanca",
    "promofans",
    "poupadinhos",
    "cupoestafixe",
    "cupoes ta fixe",
    "cupoes fixe",
    "cupoesdesconto",
    "cupoes desconto",
    "codigos desconto",
    "cuponation",
    "picodi",
    "tiendeo",
    "kimbino",
    "pechinchas",
    "cacadescontos",
    "descontinhos",
    "ofertitas",
    "nolodejesescapar",
    "contaspoupanca",
    "poupa e ganha",
    "200 porcento",
    "deco proteste",
    "proteste",
    "compradiccion",
    "xataka",
    "pplware",
    "4gnews",
)
DEAL_AGGREGATOR_HOST_RE = re.compile(
    r"(?:cupo(?:es|n|nes)|chollo(?:s|metro)?|michollo|pechincha|cacadescontos|"
    r"descontinhos|descontos|dezcontos|boacena|poupadinhos|promofans|"
    r"ofertitas|nolodejesescapar|tiendeo|kimbino|cashback|cuponation|"
    r"picodi|contaspoupanca|poupaeganha|200porcento|codigosdesconto)",
    re.IGNORECASE,
)
DEAL_AGGREGATOR_STORE_RE = re.compile(
    r"\b(?:cupoes|cupones|cupon|chollos?|michollo|pechinchas?|descontos|dezcontos|"
    r"cashback|tiendeo|kimbino|cuponation|picodi|ofertitas)\b",
    re.IGNORECASE,
)
AMAZON_HISTORY_DOMAINS = (
    "camelcamelcamel.com",
    "keepa.com",
    "savemoney.es",
    "hagglezon.com",
    "verificadordeprecios.com",
    "historialdeprecios.",
    "monitorprecios.",
    "pricehistory.",
    "pricehistoryapp.",
    "thetracktor.com",
)
AMAZON_HISTORY_STORE_WORDS = (
    "camelcamelcamel",
    "camel",
    "keepa",
    "savemoney",
    "hagglezon",
    "verificadordeprecios",
    "historialdeprecios",
    "monitorprecios",
    "pricehistory",
    "tracktor",
    "historico",
)
SHOPPING_EXCLUDED_STORES = (
    "aliexpress",
    "temu",
    "shein",
    "wish",
    "ebay",
    "picclick",
    "wallapop",
    "vinted",
    "olx",
    "custojusto",
    "dhgate",
    "banggood",
    "chollometro",
    "dezcontos",
    "portugalgeek",
    "portugal geek",
    "descontosainanas",
    "ainanas",
    "boacena",
    "querespoupar",
    "queres poupar",
    "osegredodapoupanca",
    "o segredo da poupanca",
    "segredo da poupanca",
    "cupoestafixe",
    "cupoes",
    "cupon",
    "pechinchas",
    "tiendeo",
    "kimbino",
    "deco proteste",
    "proteste",
)
SHOPPING_USED_WORDS = (
    "recondicionad",
    "reacondicionad",
    "usado",
    "usada",
    "segunda mao",
    "segunda mano",
    "refurbished",
    "used",
    "pre-owned",
    "renovado",
)
NON_EUR_CURRENCY_RE = re.compile(r"(?:us\$|\$|£|r\$|pln|zł|chf|brl|mxn|gbp|usd|cad|aud)", re.IGNORECASE)
NON_RETAILER_DOMAINS = (
    "chollometro.com",
    "chollo.to",
    "dezcontos.pt",
    "portugalgeek.",
    "descontosainanas.",
    "boacena.pt",
    "querespoupar.com",
    "osegredodapoupanca.",
    "promofans.",
    "poupadinhos.",
    "cupoestafixe.com",
    "cupoesdesconto.pt",
    "codigosdesconto.pt",
    "cuponation.",
    "picodi.",
    "tiendeo.",
    "kimbino.",
    "pechinchas.pt",
    "cacadescontos.",
    "descontinhos.",
    "michollo.",
    "ofertitas.",
    "nolodejesescapar.",
    "contaspoupanca.",
    "poupaeganha.",
    "200porcento.",
    "descontos.sapo.pt",
    "deco.proteste.pt",
    "proteste.pt",
    "ocu.org",
    "quechoisir.org",
    "rtings.com",
    "techradar.com",
    "tomsguide.com",
    "xataka.com",
    "compradiccion.com",
    "pplware.sapo.pt",
    "4gnews.pt",
    "tek.sapo.pt",
    "leak.pt",
    "t.me",
    "youtube.com",
    "youtu.be",
    "wikipedia.org",
    "reddit.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "zenodo.org",
    "github.com",
    "gitlab.com",
    "archive.org",
    "medium.com",
    "substack.com",
    "scribd.com",
    "academia.edu",
    "researchgate.net",
    "grandeconsumo.com",
    "picclick.",
    "ctt.pt",
    "sicnoticias.pt",
    "publico.pt",
    "observador.pt",
    "jn.pt",
    "dn.pt",
    "expresso.pt",
    "cmjornal.pt",
    "rtp.pt",
    "tvi.iol.pt",
    "cnnportugal.iol.pt",
    "eco.sapo.pt",
    "nit.pt",
)
FONTES_NOISE_WORDS = frozenset(
    {
        "amazon", "es", "pt", "de", "fr", "it", "uk", "com", "eu", "www",
        "preco", "precos", "base", "verificado", "verificados", "verificada",
        "habitual", "medio", "media", "minimo", "maximo", "historico", "historica",
        "pvp", "pvpr", "antes", "anterior", "atual", "direto", "sem", "com",
        "cupao", "cupoes", "na", "no", "em", "de", "da", "do", "das", "dos",
        "para", "por", "un", "unidade", "unidades", "pack", "eur", "euro", "euros",
        "referencia", "referencias", "loja", "lojas", "fonte", "fontes", "mesma",
        "equivalente", "especificacoes", "oferta", "mercado", "online", "site",
        "propria", "proprio", "listado", "registo", "valor", "valores", "cerca",
    }
)
SKIP_PRICE_DOMAINS = (
    "amazon.",
    "keepa.com",
    "kuantokusta.pt",
    "pccomponentes.com",
    "idealo.",
    "chollometro.com",
    "chollo.to",
    "youtube.com",
    "youtu.be",
    "wikipedia.org",
    "reddit.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "t.me",
    "dezcontos.pt",
    "portugalgeek.",
    "querespoupar.com",
    "osegredodapoupanca.",
    "rocketreach.",
    "yelp.",
    "pitchbook.",
    "tavily.",
    "cnbc.",
    "linkedin.",
    "crunchbase.",
    "dnb.com",
    "zoominfo.",
    "spanishdict.com",
    "wordhippo.com",
    "linguee.",
    "reverso.",
    "deepl.com",
    "translate.google.",
    "wiktionary.org",
    "priberam.pt",
    "infopedia.pt",
    "rae.es",
)
TINYSEARCH_AGGREGATOR_DOMAINS = (
    "chollometro.com",
    "chollo.to",
    "dezcontos.pt",
    "portugalgeek.pt",
    "descontosainanas.pt",
    "boacena.pt",
    "querespoupar.com",
    "osegredodapoupanca.pt",
    "osegredodapoupanca.com",
    "cupoestafixe.com",
    "promofans.pt",
    "poupadinhos.com",
)
TINYSEARCH_EXCLUDE_DOMAINS = TINYSEARCH_AGGREGATOR_DOMAINS + (
    "aliexpress.com",
    "temu.com",
    "shein.com",
    "wish.com",
    "ebay.com",
    "ebay.es",
    "picclick.es",
    "picclick.com",
    "picclick.fr",
    "wallapop.com",
    "vinted.pt",
    "vinted.es",
    "olx.pt",
    "custojusto.pt",
    "dhgate.com",
    "banggood.com",
    "youtube.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "reddit.com",
    "x.com",
    "twitter.com",
)
TINYFETCH_SKIP_DOMAINS = (
    "keepa.com",
    "chollometro.com",
    "chollo.to",
    "youtube.com",
    "youtu.be",
    "wikipedia.org",
    "reddit.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "t.me",
    "dezcontos.pt",
    "portugalgeek.",
    "descontosainanas.",
    "boacena.pt",
    "querespoupar.com",
    "osegredodapoupanca.",
    "aliexpress.",
    "temu.",
    "shein.",
    "wish.",
    "ebay.",
    "picclick.",
    "wallapop.",
    "vinted.",
    "olx.",
    "custojusto.",
    "dhgate.",
    "banggood.",
    "rocketreach.",
    "yelp.",
    "pitchbook.",
    "tavily.",
    "cnbc.",
    "linkedin.",
    "crunchbase.",
    "dnb.com",
    "zoominfo.",
    "spanishdict.com",
    "wordhippo.com",
    "linguee.",
    "reverso.",
    "deepl.com",
    "translate.google.",
    "wiktionary.org",
    "priberam.pt",
    "infopedia.pt",
    "rae.es",
)
MD_PRICE_STOP_SECTION_RE = re.compile(
    r"(?:produtos?\s+relacionad|productos?\s+relacionad|tamb[ée]m\s+(?:pode|poder[áa])\s+gostar|"
    r"quem\s+viu\s+este|clientes\s+tamb[ée]m|otros\s+clientes|recomenda[çc][õo]es|recomendados\s+para|"
    r"outros\s+produtos|similar\s+products|related\s+products|you\s+may\s+also\s+like|frequently\s+bought)",
    re.IGNORECASE,
)
MD_PRICE_NOISE_LINE_RE = re.compile(
    r"(?:env[ií]o\s+gr[áa]tis|portes\s+gr[áa]tis|free\s+shipping|a\s+partir\s+de|acima\s+de|"
    r"sem\s+juros|sin\s+intereses|presta[çc][õo]es|mensalidade|cuota(?:s)?|/m[êe]s\b|por\s+m[êe]s|"
    r"poupe\s+|poupa\s+|ahorra\s+|economize\s+|desconto\s+de|descuento\s+de|cup[ãa]o\s+de|cup[óo]n\s+de|"
    r"vale\s+de|cashback|pontos|puntos|cart[ãa]o\s+de\s+cr[ée]dito|financiamento|financiaci[óo]n|"
    r"\b(?:antes|pvpr|pvp\s+recomendado|pre[çc]o\s+anterior|precio\s+anterior)\b)",
    re.IGNORECASE,
)
MD_STRIKE_PRICE_RE = re.compile(r"~~[^~]{0,40}~~")
VINTED_STATUS_LABELS = {
    6: "Novo c/ etiqueta",
    1: "Novo s/ etiqueta",
    2: "Muito bom",
    3: "Bom",
    4: "Satisfatório",
}
VINTED_GOOD_STATUS_IDS = frozenset({6, 1, 2})
VINTED_GOOD_STATUS_RE = re.compile(
    r"(?:\bnew\b|\bnovo\b|\bnuevo\b|\bneuf\b|\bnuovo\b|\bneu\b|"
    r"muito\s+bom|muy\s+buen[oa]|very\s+good|tr[èe]s\s+bon|ottim[oe]|sehr\s+gut)",
    re.IGNORECASE,
)
VINTED_EXCLUDED_CATEGORIES_RE = re.compile(
    r"\b(?:"
    r"fraldas?|pa[ñn]al(?:es)?|toalhitas?|toallitas?|dodot|pampers|huggies|"
    r"detergentes?|amaciador(?:es)?|suavizante|lix[íi]via|lej[íi]a|lava[- ]?lou[çc]a|lavavajillas|"
    r"c[áa]psulas?\s+(?:de\s+)?(?:caf[ée]|detergente|roupa|lou[çc]a)|pastilhas?\s+(?:de\s+)?(?:lou[çc]a|m[áa]quina)|"
    r"caf[ée]\s+em\s+gr[ãa]o|caf[ée]\s+mo[íi]do|nespresso|dolce\s+gusto|delta\s+q|ch[áa]\b|"
    r"azeite|aceite|chocolate|bolachas?|galletas?|cereais|cereales|leite\s+em\s+p[óo]|f[óo]rmula\s+infantil|papa\s+l[áa]ctea|"
    r"prote[íi]na|whey|creatina|colag[ée]nio|suplementos?|vitaminas?|magn[ée]sio|[óo]mega\s*3|zinco|probi[óo]ticos?|"
    r"champ[ôo]|shampoo|condicionador|gel\s+de\s+banho|sabonete|desodorizante|desodorante|"
    r"creme\s+(?:facial|hidratante|solar|corpo)|s[ée]rum|protetor\s+solar|protector\s+solar|"
    r"pasta\s+de\s+dentes|dent[íi]frico|fio\s+dent[áa]rio|elixir\s+bucal|"
    r"l[âa]minas?\s+de\s+barbear|recargas?\s+(?:de\s+)?(?:l[âa]minas|escova|cabe[çc]as|ambientador)|"
    r"papel\s+higi[ée]nico|rolos?\s+de\s+cozinha|guardanapos?|sacos?\s+de\s+lixo|"
    r"ra[çc][ãa]o|pienso|comida\s+(?:de\s+|para\s+)?(?:c[ãa]o|gato|perro)|areia\s+(?:de\s+|para\s+)?gato|"
    r"pilhas?\s+(?:aa|aaa|alcalinas)|preservativos?|pensos?\s+higi[ée]nicos|tamp[õo]es"
    r")\b",
    re.IGNORECASE,
)
VINTED_ACCESSORY_NOISE_WORDS = (
    "caixa vazia",
    "caja vacia",
    "boite vide",
    "empty box",
    "apenas caixa",
    "solo caja",
    "para pecas",
    "para piezas",
    "pour pieces",
    "avariado",
    "averiado",
    "estragado",
    "no funciona",
    "nao funciona",
    "defeito",
    "defecto",
    "roto",
    "carregador",
    "cargador",
    "chargeur",
    "capa",
    "funda",
    "coque",
    "pelicula",
    "protector",
    "cabo",
    "cable",
    "comando",
    "mando",
    "adaptador",
    "recarga",
    "recambio",
    "manual",
    "instrucoes",
)

SKIP_PRICE_TLDS = (
    ".br",
    ".mx",
    ".com.pe",
    ".com.ar",
    ".com.co",
    ".cl",
    ".hu",
    ".pl",
    ".cz",
    ".ro",
    ".ch",
    ".co.uk",
    ".se",
    ".dk",
    ".no",
    ".bg",
)
IMAGE_URL_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".bmp",
)
SKIP_PRICE_EXTS = (
    ".pdf",
    ".zip",
    ".xml",
    ".txt",
    ".csv",
    ".tsv",
    ".json",
    ".gz",
    ".tar",
    ".rar",
    ".7z",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
) + IMAGE_URL_EXTS
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}


class RateLimitReached(Exception):
    pass


class TimeBudgetReached(Exception):
    pass


class FatalAPIError(Exception):
    pass


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    state["seen_ids"] = state["seen_ids"][-MAX_SEEN_IDS:]
    for fp_field in ("evaluated_fingerprints", "alerted_fingerprints"):
        if isinstance(state.get(fp_field), list):
            state[fp_field] = state[fp_field][-MAX_FINGERPRINTS:]
    SEEN_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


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


def get_gemini_day_start_ts(ref_dt: datetime | None = None) -> float:
    try:
        tz = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=-8))
    now_pt = ref_dt.astimezone(tz) if ref_dt is not None else datetime.now(tz)
    midnight_pt = now_pt.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_pt.timestamp()


def _compact_api_error_detail(raw_text: str, max_len: int = 240) -> str:
    s = str(raw_text or "").strip()
    if not s:
        return "sem detalhe"
    extracted = ""
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                extracted = str(err.get("message"))
            elif isinstance(err, str) and err:
                extracted = err
            elif parsed.get("message"):
                extracted = str(parsed.get("message"))
    except Exception:
        pass
    if not extracted:
        m_msg = re.search(r"['\"]message['\"]\s*:\s*['\"]([^'\"]{10,400})['\"]", s)
        if m_msg:
            extracted = m_msg.group(1)
    cleaned = re.sub(r"\s+", " ", (extracted or s)).strip()
    return truncate_utf16(cleaned, max_len)


def parse_retry_delay_seconds(exc_str: str) -> float | None:
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", exc_str)
    if m:
        return float(m.group(1))
    m_in = re.search(
        r"try\s+again\s+in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?",
        exc_str,
        re.IGNORECASE,
    )
    if m_in and any(m_in.groups()):
        hours = float(m_in.group(1) or 0)
        mins = float(m_in.group(2) or 0)
        secs = float(m_in.group(3) or 0)
        total = hours * 3600 + mins * 60 + secs
        if total > 0:
            return total
    return None


def _compute_temp_cooldown_seconds(retry_s: float | None, cfg: dict | None = None) -> float:
    cfg_d = cfg if isinstance(cfg, dict) else {}
    min_s = max(300.0, to_float(cfg_d.get("rate_limit_cooldown_min_minutes", 20), 20.0) * 60.0)
    max_s = max(min_s, to_float(cfg_d.get("rate_limit_cooldown_max_minutes", 30), 30.0) * 60.0)
    base = float(retry_s) if retry_s and retry_s > 0 else min_s
    return min(max(base, min_s), max_s)


def classify_gemini_429(exc: Exception, cfg: dict | None = None) -> tuple[str, float, str]:
    """Classifica erro 429 Gemini -> (kind: 'rpd'|'tpd'|'cooldown'|'transient', wait_s, detail)."""
    s = str(exc)
    low = s.lower()
    detail = _compact_api_error_detail(s)
    if any(tok in low for tok in ("tokensperday", "tokens per day", "inputtokenspermodelperday", "tpd")):
        return "tpd", 0.0, detail
    if any(tok in low for tok in ("generaterequestsperday", "requests per day", "per_day", "rpd", "daily")):
        return "rpd", 0.0, detail
    delay = parse_retry_delay_seconds(s)
    if delay is not None and delay > 120:
        return "cooldown", _compute_temp_cooldown_seconds(delay, cfg), detail
    return "transient", float(delay or 0.0), detail


def classify_openai_compat_429(
    resp_text: str,
    retry_after_hdr: str = "",
    cfg: dict | None = None,
) -> tuple[str, float, str]:
    """Classifica erro 429 de APIs OpenAI-compat (Groq/NVIDIA/OpenRouter) -> (kind, wait_s, detail)."""
    low = str(resp_text or "").lower()
    detail = _compact_api_error_detail(resp_text)
    if "tokens per day" in low or "tokens-per-day" in low or re.search(r"\btpd\b", low):
        return "tpd", 0.0, detail
    if (
        any(
            tok in low
            for tok in (
                "requests per day",
                "free-models-per-day",
                "per-day",
                "per day",
                "daily",
            )
        )
        or re.search(r"\brpd\b", low)
    ):
        return "rpd", 0.0, detail
    retry_s: float | None = None
    try:
        if retry_after_hdr and float(retry_after_hdr) > 0:
            retry_s = float(retry_after_hdr)
    except ValueError:
        pass
    if retry_s is None:
        retry_s = parse_retry_delay_seconds(resp_text)
    if retry_s is not None and retry_s > 120:
        return "cooldown", _compute_temp_cooldown_seconds(retry_s, cfg), detail
    return "transient", float(retry_s or 0.0), detail


def classify_groq_429(
    resp_text: str,
    retry_after_hdr: str = "",
    cfg: dict | None = None,
) -> tuple[str, float, str]:
    return classify_openai_compat_429(resp_text, retry_after_hdr, cfg)


def is_daily_quota_error(exc: Exception) -> bool:
    kind, _wait_s, _detail = classify_gemini_429(exc)
    return kind in ("rpd", "tpd")


def get_model_exhaustion_info(
    exhausted: dict | None,
    model_name: str,
    now_ts: float | None = None,
    ref_dt: datetime | None = None,
) -> dict | None:
    if not isinstance(exhausted, dict):
        return None
    lookup_key = model_name
    if lookup_key not in exhausted:
        prov = get_external_llm_provider(model_name)
        shared_key = f"{prov}:*" if prov else ""
        if shared_key and shared_key in exhausted:
            lookup_key = shared_key
        else:
            return None
    raw = exhausted.get(lookup_key)
    if isinstance(raw, dict):
        ts = to_float(raw.get("ts"), 0.0)
        kind = str(raw.get("kind") or "daily").strip().lower()
        until = to_float(raw.get("until"), 0.0)
        detail = str(raw.get("detail") or "").strip()
    else:
        ts = to_float(raw, 0.0)
        kind = "daily"
        until = 0.0
        detail = ""

    m_start = get_model_day_start_ts(model_name, ref_dt=ref_dt)
    eval_ts = ref_dt.timestamp() if ref_dt is not None else (now_ts if now_ts is not None else time.time())
    if ts <= 0 or ts < m_start:
        return None
    if ref_dt is not None and ts > eval_ts:
        return None
    if kind == "cooldown":
        if until <= eval_ts:
            return None
        rem_min = max(1, int((until - eval_ts + 59) // 60))
        return {"ts": ts, "kind": "cooldown", "until": until, "detail": detail, "remaining_min": rem_min}
    return {"ts": ts, "kind": kind if kind in ("rpd", "tpd") else "daily", "until": 0.0, "detail": detail, "remaining_min": 0}


def is_model_blocked(
    exhausted: dict | None,
    model_name: str,
    now_ts: float | None = None,
) -> bool:
    return get_model_exhaustion_info(exhausted, model_name, now_ts=now_ts) is not None


def record_model_quota_block(
    state: dict | None,
    model_name: str,
    kind: str,
    wait_s: float = 0.0,
    detail: str = "",
    now_ts: float | None = None,
) -> dict:
    now = float(now_ts if now_ts is not None else time.time())
    norm_k = str(kind or "daily").strip().lower()
    if norm_k == "cooldown":
        entry = {
            "ts": int(now),
            "kind": "cooldown",
            "until": int(now + max(60.0, float(wait_s or 1200.0))),
            "detail": truncate_utf16(str(detail or "").strip(), 140),
        }
    else:
        entry = {
            "ts": int(now),
            "kind": norm_k if norm_k in ("rpd", "tpd") else "daily",
            "detail": truncate_utf16(str(detail or "").strip(), 140),
        }
    if isinstance(state, dict):
        ex = state.setdefault("exhausted_models", {})
        if isinstance(ex, dict):
            ex[model_name] = entry
    return entry


def format_model_block_tag(info: dict | None) -> str:
    if not isinstance(info, dict):
        return ""
    kind = str(info.get("kind") or "daily").strip().lower()
    if kind == "rpd":
        return " ⛔ esgotado (RPD)"
    if kind == "tpd":
        return " ⛔ esgotado (TPD)"
    if kind == "cooldown":
        rem = int(info.get("remaining_min") or 0)
        return f" ⏳ pausa temporária ({rem}m)" if rem > 0 else " ⏳ pausa temporária"
    return " ⛔ esgotado"


def prune_exhausted_models(raw_exhausted: dict | None, now_ts: float | None = None) -> dict:
    if not isinstance(raw_exhausted, dict):
        return {}
    now = float(now_ts if now_ts is not None else time.time())
    kept = {}
    for m, val in raw_exhausted.items():
        if get_model_exhaustion_info({m: val}, m, now_ts=now) is not None:
            kept[m] = val
    return kept


def get_utc_day_start_ts(ref_dt: datetime | None = None) -> float:
    now_utc = ref_dt.astimezone(timezone.utc) if ref_dt is not None else datetime.now(timezone.utc)
    midnight_utc = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_utc.timestamp()


def get_utc_date_str(ref_dt: datetime | None = None) -> str:
    now_utc = ref_dt.astimezone(timezone.utc) if ref_dt is not None else datetime.now(timezone.utc)
    return now_utc.strftime("%Y-%m-%d")


def prune_search_usage(raw_usage: dict | None) -> dict[str, dict[str, int]]:
    if not isinstance(raw_usage, dict):
        return {}
    now_utc = datetime.now(timezone.utc)
    cutoff_str = (now_utc - timedelta(days=35)).strftime("%Y-%m-%d")
    month_prefix = now_utc.strftime("%Y-%m-")
    cleaned: dict[str, dict[str, int]] = {}
    for prov, days_map in raw_usage.items():
        if not isinstance(days_map, dict):
            continue
        kept: dict[str, int] = {}
        for day_k, cnt in days_map.items():
            day_s = str(day_k).strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", day_s):
                continue
            if day_s < cutoff_str and not day_s.startswith(month_prefix):
                continue
            try:
                val = int(cnt)
            except (TypeError, ValueError):
                continue
            if val > 0:
                kept[day_s] = val
        if kept:
            cleaned[str(prov)] = dict(sorted(kept.items()))
    return cleaned


def prune_search_provider_errors(
    raw_errors: dict | None,
    day_start_ts: float | None = None,
) -> dict[str, dict]:
    if not isinstance(raw_errors, dict):
        return {}
    cutoff = day_start_ts if day_start_ts is not None else get_utc_day_start_ts()
    cleaned: dict[str, dict] = {}
    for prov, info in raw_errors.items():
        p = str(prov).strip().lower()
        if not p or not isinstance(info, dict):
            continue
        ts = to_float(info.get("ts"), 0.0)
        reason = str(info.get("reason") or "").strip()[:60]
        if ts >= cutoff and reason:
            entry: dict = {"ts": int(ts), "reason": reason}
            if bool(info.get("blocked")):
                entry["blocked"] = True
            cleaned[p] = entry
    return cleaned


def record_search_provider_error(
    state: dict | None,
    provider: str,
    reason: str,
    blocked: bool = False,
) -> None:
    if not isinstance(state, dict) or not provider or not reason:
        return
    errs = state.setdefault("search_provider_errors", {})
    if not isinstance(errs, dict):
        errs = {}
        state["search_provider_errors"] = errs
    entry: dict = {
        "ts": int(time.time()),
        "reason": str(reason).strip()[:60],
    }
    if blocked:
        entry["blocked"] = True
    errs[str(provider).strip().lower()] = entry


def is_search_provider_blocked(
    state: dict | None,
    provider: str,
    day_start_ts: float | None = None,
) -> bool:
    if not isinstance(state, dict) or not provider:
        return False
    errs = state.get("search_provider_errors")
    if not isinstance(errs, dict):
        return False
    info = errs.get(str(provider).strip().lower())
    if not isinstance(info, dict) or not bool(info.get("blocked")):
        return False
    cutoff = day_start_ts if day_start_ts is not None else get_utc_day_start_ts()
    return to_float(info.get("ts"), 0.0) >= cutoff


def clear_search_provider_error(state: dict | None, provider: str) -> None:
    if not isinstance(state, dict) or not provider:
        return
    errs = state.get("search_provider_errors")
    if isinstance(errs, dict):
        errs.pop(str(provider).strip().lower(), None)


def get_search_provider_cap(provider: str, cfg: dict | None) -> int:
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if provider == "tinysearch":
        return max(0, int(cfg_d.get("tinysearch_daily_cap", 0) or 0))
    if provider == "tinyfetch":
        if "tinyfetch_daily_cap" in cfg_d:
            return max(0, int(cfg_d.get("tinyfetch_daily_cap") or 0))
        return 900
    if provider == "tavily":
        return max(0, int(cfg_d.get("tavily_daily_cap", 0) or 0))
    if provider == "exa":
        return max(0, int(cfg_d.get("exa_daily_cap", 0) or 0))
    if provider == "google_shopping":
        return max(0, int(cfg_d.get("serpapi_daily_cap", 8) or 0))
    if provider == "vinted":
        if "vinted_daily_cap" in cfg_d:
            return max(0, int(cfg_d.get("vinted_daily_cap") or 0))
        return 10
    return 0


def get_search_usage_counts(
    state: dict | None,
    provider: str,
    ref_dt: datetime | None = None,
) -> tuple[int, int]:
    if not isinstance(state, dict):
        return 0, 0
    usage = state.get("search_usage")
    if not isinstance(usage, dict):
        return 0, 0
    days_map = usage.get(provider)
    if not isinstance(days_map, dict):
        return 0, 0
    today_str = get_utc_date_str(ref_dt)
    month_prefix = today_str[:8]
    today_cnt = int(days_map.get(today_str, 0) or 0)
    month_cnt = sum(
        int(v or 0)
        for k, v in days_map.items()
        if isinstance(k, str) and k.startswith(month_prefix) and (ref_dt is None or k <= today_str)
    )
    return today_cnt, month_cnt


def increment_search_usage(state: dict | None, provider: str, count: int = 1) -> tuple[int, int]:
    if (
        not isinstance(state, dict)
        or provider not in ("tinysearch", "tinyfetch", "tavily", "exa", "ddgs", "google_shopping", "vinted")
        or int(count) <= 0
    ):
        return 0, 0
    usage = state.setdefault("search_usage", {})
    if not isinstance(usage, dict):
        usage = {}
        state["search_usage"] = usage
    days_map = usage.setdefault(provider, {})
    if not isinstance(days_map, dict):
        days_map = {}
        usage[provider] = days_map
    today_str = get_utc_date_str()
    days_map[today_str] = int(days_map.get(today_str, 0) or 0) + int(count)
    return get_search_usage_counts(state, provider)


def get_local_date_str(cfg: dict | None = None, ref_dt: datetime | None = None) -> str:
    tz = _get_daily_status_tz(cfg if isinstance(cfg, dict) else {})
    now_u = ref_dt.astimezone(timezone.utc) if ref_dt is not None else datetime.now(timezone.utc)
    return now_u.astimezone(tz).strftime("%Y-%m-%d")


def prune_channel_activity(
    raw_activity: dict | None,
    cfg: dict | None = None,
) -> dict[str, dict[str, dict[str, int]]]:
    if not isinstance(raw_activity, dict):
        return {}
    tz = _get_daily_status_tz(cfg if isinstance(cfg, dict) else {})
    now_local = datetime.now(timezone.utc).astimezone(tz)
    cutoff_str = (now_local - timedelta(days=35)).strftime("%Y-%m-%d")
    month_prefix = now_local.strftime("%Y-%m-")
    cleaned: dict[str, dict[str, dict[str, int]]] = {}
    for slug, days_map in raw_activity.items():
        s_key = str(slug or "").strip().lstrip("@").lower()
        if not s_key or not isinstance(days_map, dict):
            continue
        kept_days: dict[str, dict[str, int]] = {}
        for day_k, metrics in days_map.items():
            day_s = str(day_k).strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", day_s):
                continue
            if day_s < cutoff_str and not day_s.startswith(month_prefix):
                continue
            if not isinstance(metrics, dict):
                continue
            row: dict[str, int] = {}
            for m_key in ("seen", "evaluated", "published", "super_published"):
                try:
                    val = int(metrics.get(m_key, 0) or 0)
                except (TypeError, ValueError):
                    val = 0
                if val > 0:
                    row[m_key] = val
            if row:
                kept_days[day_s] = row
        if kept_days:
            cleaned[s_key] = dict(sorted(kept_days.items()))
    return cleaned


def increment_channel_activity(
    state: dict | None,
    channel_slug: str,
    cfg: dict | None = None,
    seen: int = 0,
    evaluated: int = 0,
    published: int = 0,
    super_published: int = 0,
    ref_dt: datetime | None = None,
) -> None:
    if not isinstance(state, dict):
        return
    s_key = str(channel_slug or "").strip().lstrip("@").lower()
    if not s_key:
        return
    if int(seen) <= 0 and int(evaluated) <= 0 and int(published) <= 0 and int(super_published) <= 0:
        return
    act = state.setdefault("channel_activity", {})
    if not isinstance(act, dict):
        act = {}
        state["channel_activity"] = act
    days_map = act.setdefault(s_key, {})
    if not isinstance(days_map, dict):
        days_map = {}
        act[s_key] = days_map
    day_s = get_local_date_str(cfg, ref_dt=ref_dt)
    row = days_map.setdefault(day_s, {})
    if not isinstance(row, dict):
        row = {}
        days_map[day_s] = row
    if int(seen) > 0:
        row["seen"] = int(row.get("seen", 0) or 0) + int(seen)
    if int(evaluated) > 0:
        row["evaluated"] = int(row.get("evaluated", 0) or 0) + int(evaluated)
    if int(published) > 0:
        row["published"] = int(row.get("published", 0) or 0) + int(published)
    if int(super_published) > 0:
        row["super_published"] = int(row.get("super_published", 0) or 0) + int(super_published)


def get_channel_activity_extended(
    state: dict | None,
    channel_slug: str,
    cfg: dict | None = None,
    ref_dt: datetime | None = None,
) -> tuple[int, int, int, int, int, int, int]:
    """Devolve (analisadas_hoje, lidas_hoje, pub_hoje, super_hoje, analisadas_mes, pub_mes, super_mes)."""
    if not isinstance(state, dict):
        return 0, 0, 0, 0, 0, 0, 0
    s_key = str(channel_slug or "").strip().lstrip("@").lower()
    if not s_key:
        return 0, 0, 0, 0, 0, 0, 0
    act = state.get("channel_activity")
    if not isinstance(act, dict):
        return 0, 0, 0, 0, 0, 0, 0
    days_map = act.get(s_key)
    if not isinstance(days_map, dict):
        return 0, 0, 0, 0, 0, 0, 0
    today_str = get_local_date_str(cfg, ref_dt=ref_dt)
    month_prefix = today_str[:8]
    today_row = days_map.get(today_str)
    if not isinstance(today_row, dict):
        today_row = {}
    eval_today = int(today_row.get("evaluated", 0) or 0)
    seen_today = int(today_row.get("seen", 0) or 0)
    pub_today = int(today_row.get("published", 0) or 0)
    super_today = min(pub_today, int(today_row.get("super_published", 0) or 0))
    eval_month = 0
    pub_month = 0
    super_month = 0
    for day_k, row in days_map.items():
        if not isinstance(day_k, str) or not isinstance(row, dict):
            continue
        if day_k.startswith(month_prefix) and (ref_dt is None or day_k <= today_str):
            eval_month += int(row.get("evaluated", 0) or 0)
            p_day = int(row.get("published", 0) or 0)
            pub_month += p_day
            super_month += min(p_day, int(row.get("super_published", 0) or 0))
    return eval_today, seen_today, pub_today, super_today, eval_month, pub_month, super_month


def get_channel_activity_counts(
    state: dict | None,
    channel_slug: str,
    cfg: dict | None = None,
    ref_dt: datetime | None = None,
) -> tuple[int, int, int, int]:
    """Devolve (analisadas_hoje, lidas_hoje, publicadas_hoje, analisadas_mes)."""
    e_t, s_t, p_t, _sp_t, e_m, _p_m, _sp_m = get_channel_activity_extended(
        state, channel_slug, cfg=cfg, ref_dt=ref_dt
    )
    return e_t, s_t, p_t, e_m


DAILY_METRIC_KEYS = (
    "e1_candidates",
    "e2_audited",
    "e2_approved",
    "e2_rejected",
    "e2_batches",
    "e2_batches_vision",
    "rej_low_disc",
    "rej_no_sources",
    "rej_low_qual",
    "rej_dup",
    "rej_local",
    "rej_other",
    "amz_eu_checked",
    "amz_eu_cheaper",
    "amz_eu_rescued",
    "ss_private_sent",
    "manual_published",
)
MODEL_ERROR_BUCKETS = ("429", "5xx", "404", "to", "json", "err")
MODEL_ERROR_LABELS = {
    "429": "429",
    "5xx": "5xx",
    "404": "404",
    "to": "timeout",
    "json": "JSON",
    "err": "erro",
}
REJECTION_BUCKET_LABELS = {
    "rej_low_disc": "desc. baixo",
    "rej_no_sources": "sem fontes",
    "rej_local": "filtro",
    "rej_dup": "dup.",
    "rej_low_qual": "qual. baixa",
    "rej_other": "outros",
}


def prune_daily_metrics(
    raw_metrics: dict | None,
    cfg: dict | None = None,
) -> dict[str, dict]:
    if not isinstance(raw_metrics, dict):
        return {}
    tz = _get_daily_status_tz(cfg if isinstance(cfg, dict) else {})
    now_local = datetime.now(timezone.utc).astimezone(tz)
    cutoff_str = (now_local - timedelta(days=35)).strftime("%Y-%m-%d")
    month_prefix = now_local.strftime("%Y-%m-")
    cleaned: dict[str, dict] = {}

    for day_k, row in raw_metrics.items():
        day_s = str(day_k).strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day_s):
            continue
        if day_s < cutoff_str and not day_s.startswith(month_prefix):
            continue
        if not isinstance(row, dict):
            continue
        clean_row: dict = {}
        for mk in DAILY_METRIC_KEYS:
            try:
                val = int(row.get(mk, 0) or 0)
            except (TypeError, ValueError):
                val = 0
            if val > 0:
                clean_row[mk] = val
        raw_me = row.get("model_errors")
        if isinstance(raw_me, dict):
            clean_me: dict[str, dict[str, int]] = {}
            for m_name, b_map in raw_me.items():
                m_key = str(m_name or "").strip()
                if not m_key or not isinstance(b_map, dict):
                    continue
                clean_b: dict[str, int] = {}
                for bk in MODEL_ERROR_BUCKETS:
                    try:
                        bv = int(b_map.get(bk, 0) or 0)
                    except (TypeError, ValueError):
                        bv = 0
                    if bv > 0:
                        clean_b[bk] = bv
                if clean_b:
                    clean_me[m_key] = clean_b
            if clean_me:
                clean_row["model_errors"] = clean_me
        if clean_row:
            cleaned[day_s] = clean_row

    return dict(sorted(cleaned.items())[-35:])


def increment_daily_metric(
    state: dict | None,
    metric_key: str,
    cfg: dict | None = None,
    amount: int = 1,
    ref_dt: datetime | None = None,
) -> None:
    if not isinstance(state, dict) or metric_key not in DAILY_METRIC_KEYS or int(amount) <= 0:
        return
    dm = state.setdefault("daily_metrics", {})
    if not isinstance(dm, dict):
        dm = {}
        state["daily_metrics"] = dm
    day_s = get_local_date_str(cfg, ref_dt=ref_dt)
    row = dm.setdefault(day_s, {})
    if not isinstance(row, dict):
        row = {}
        dm[day_s] = row
    row[metric_key] = int(row.get(metric_key, 0) or 0) + int(amount)


def record_model_error(
    state: dict | None,
    model_name: str,
    err_bucket: str,
    cfg: dict | None = None,
    ref_dt: datetime | None = None,
) -> None:
    if not isinstance(state, dict):
        return
    m_key = str(model_name or "").strip()
    if not m_key:
        return
    bucket = err_bucket if err_bucket in MODEL_ERROR_BUCKETS else "err"
    dm = state.setdefault("daily_metrics", {})
    if not isinstance(dm, dict):
        dm = {}
        state["daily_metrics"] = dm
    day_s = get_local_date_str(cfg, ref_dt=ref_dt)
    row = dm.setdefault(day_s, {})
    if not isinstance(row, dict):
        row = {}
        dm[day_s] = row
    me = row.setdefault("model_errors", {})
    if not isinstance(me, dict):
        me = {}
        row["model_errors"] = me
    m_map = me.setdefault(m_key, {})
    if not isinstance(m_map, dict):
        m_map = {}
        me[m_key] = m_map
    m_map[bucket] = int(m_map.get(bucket, 0) or 0) + 1


def classify_model_error_bucket(err_kind: str, status_text: str = "") -> str:
    st = str(status_text or "")
    st_low = st.lower()
    if "429" in st or err_kind in ("rate_limited", "quota_blocked", "daily_exhausted"):
        return "429"
    if "timeout" in st_low or "timed out" in st_low or err_kind == "time_budget":
        return "to"
    if any(code in st for code in ("500", "502", "503", "504")) or err_kind == "server_unavailable":
        return "5xx"
    if "404" in st:
        return "404"
    if err_kind == "invalid_output":
        return "json"
    return "err"


def classify_rejection_reason(verdict: dict | None) -> str:
    if not isinstance(verdict, dict):
        return "rej_other"
    if normalize_quality_rating(verdict.get("valor_compra")) == "baixo":
        return "rej_low_qual"
    just_norm = normalize_text(str(verdict.get("justificacao") or ""))
    if "qualidade/preco baixa" in just_norm or "qualidade preco baixa" in just_norm:
        return "rej_low_qual"
    conf = str(verdict.get("confianca") or "").strip().lower()
    if conf != "alta" or any(
        tok in just_norm
        for tok in (
            "fonte(s) externa(s)",
            "unica fonte",
            "sem historico",
            "tracker verificado",
            "agregador de descontos",
            "evidencia insuficiente",
            "sem referencia",
            "falta de evidencia",
            "faltam fontes",
            "ausencia de pelo menos",
        )
    ):
        return "rej_no_sources"
    if any(
        tok in just_norm
        for tok in (
            "mediana real",
            "teto media 90d",
            "abaixo do limiar",
            "em linha com o mercado",
            "preco normal",
            "acima do maximo",
            "desconto real",
            "sem desconto",
            "abaixo do minimo",
            "desconto insuficiente",
        )
    ):
        return "rej_low_disc"
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    if promo > 0 and mkt > 0:
        return "rej_low_disc"
    return "rej_other"


def format_model_errors_badge(err_map: dict | None) -> str:
    if not isinstance(err_map, dict) or not err_map:
        return ""
    items = []
    for bk in MODEL_ERROR_BUCKETS:
        cnt = int(err_map.get(bk, 0) or 0)
        if cnt > 0:
            items.append((cnt, MODEL_ERROR_LABELS.get(bk, bk)))
    if not items:
        return ""
    items.sort(key=lambda x: -x[0])
    parts = [f"{cnt}× {lbl}" for cnt, lbl in items[:2]]
    return f" ({', '.join(parts)})"


def get_daily_metrics_row(
    state: dict | None,
    cfg: dict | None = None,
    ref_dt: datetime | None = None,
) -> dict:
    if not isinstance(state, dict):
        return {}
    dm = state.get("daily_metrics")
    if not isinstance(dm, dict):
        return {}
    day_s = get_local_date_str(cfg, ref_dt=ref_dt)
    row = dm.get(day_s)
    return row if isinstance(row, dict) else {}


def _resolve_cand_channel_slug(cand: dict | None, cfg: dict | None = None) -> str:
    if not isinstance(cand, dict):
        return ""
    explicit = str(cand.get("channel_slug") or "").strip().lstrip("@").lower()
    if explicit:
        return explicit
    pid = str((cand.get("post") or {}).get("id") or "").strip()
    if "/" in pid:
        prefix = pid.split("/", 1)[0].strip().lstrip("@").lower()
        if prefix and prefix != "manual":
            return prefix
    ch_name = normalize_text(str(cand.get("channel_name") or ""))
    if ch_name and isinstance(cfg, dict):
        for ch_item in get_channels(cfg):
            if normalize_text(str(ch_item.get("name") or "")) == ch_name:
                return str(ch_item.get("slug") or "").strip().lstrip("@").lower()
    return ""


def format_provider_usage_badge(provider: str, today_cnt: int, month_cnt: int, cap: int = 0) -> str:
    if today_cnt <= 0 and month_cnt <= 0:
        return ""
    today_part = f"{today_cnt}/{cap} hoje" if cap > 0 else f"{today_cnt} hoje"
    if month_cnt > 0:
        return f"{today_part}, {month_cnt} mês"
    return today_part


def format_search_sources_label(search_meta: dict | None, compact: bool = False) -> str:
    if not isinstance(search_meta, dict):
        return "-"
    sources = search_meta.get("sources") or []
    if not sources:
        return "-"
    badges = search_meta.get("source_usage") or {}
    parts: list[str] = []
    for src_name in sources:
        badge = str(badges.get(src_name, "")).strip()
        if compact and badge:
            badge = badge.split(",", 1)[0].strip()
            badge = re.sub(r"\s+hoje\b", "", badge, flags=re.IGNORECASE).strip()
        parts.append(f"{src_name} ({badge})" if badge else str(src_name))
    return ", ".join(parts) or "-"


def format_compact_audit_status(audit_status: str) -> str:
    s = str(audit_status or "-").strip()
    if not s or s == "-":
        return "-"
    s = re.sub(r"^Validado\s+em\s+lote\s+por\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^Validado\s+por\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+hoje\)", ")", s, flags=re.IGNORECASE)
    return s.strip() or "-"


def prune_channel_price_history(
    raw_history: dict | None,
    max_days: int = DEFAULT_CHANNEL_HISTORY_DAYS,
    now_ts: float | None = None,
) -> dict[str, list[dict]]:
    if not isinstance(raw_history, dict):
        return {}
    now = now_ts if now_ts is not None else time.time()
    cutoff = now - max(1, int(max_days)) * 86400
    cleaned: dict[str, list[dict]] = {}

    for key, entries in raw_history.items():
        k = str(key).strip()
        if not k or is_non_product_url_key(k) or not isinstance(entries, list):
            continue
        valid_entries: list[dict] = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            ts = to_float(e.get("ts"), 0.0)
            p = round(to_float(e.get("p"), 0.0), 2)
            ch = str(e.get("ch") or "").strip()[:40]
            if ts >= cutoff and 0 < p < 50000:
                valid_entries.append({"ts": int(ts), "p": p, "ch": ch})
        if valid_entries:
            valid_entries.sort(key=lambda x: x["ts"])
            cleaned[k] = valid_entries[-MAX_CHANNEL_HISTORY_ENTRIES:]

    if len(cleaned) > MAX_CHANNEL_HISTORY_KEYS:
        ordered_keys = sorted(
            cleaned.keys(),
            key=lambda k: cleaned[k][-1]["ts"],
        )[-MAX_CHANNEL_HISTORY_KEYS:]
        cleaned = {k: cleaned[k] for k in ordered_keys}

    return cleaned


def record_channel_price(
    state: dict | None,
    cooldown_key: str | None,
    price_eur: float,
    channel_name: str,
    now_ts: float | None = None,
) -> bool:
    if not isinstance(state, dict) or not cooldown_key or is_non_product_url_key(cooldown_key):
        return False
    price = round(to_float(price_eur, 0.0), 2)
    if not (0 < price < 50000):
        return False
    now = int(now_ts if now_ts is not None else time.time())
    hist = state.setdefault("channel_price_history", {})
    if not isinstance(hist, dict):
        hist = {}
        state["channel_price_history"] = hist

    entries = hist.get(cooldown_key)
    if not isinstance(entries, list):
        entries = []
        hist[cooldown_key] = entries

    # Deduplicate same price reported within 12 hours
    for prev in reversed(entries):
        if not isinstance(prev, dict):
            continue
        prev_ts = to_float(prev.get("ts"), 0.0)
        if (now - prev_ts) > 12 * 3600:
            break
        if abs(to_float(prev.get("p"), 0.0) - price) <= 0.01:
            return False

    entries.append({"ts": now, "p": price, "ch": str(channel_name or "").strip()[:40]})
    if len(entries) > MAX_CHANNEL_HISTORY_ENTRIES:
        del entries[:-MAX_CHANNEL_HISTORY_ENTRIES]
    return True


def summarize_channel_history(
    state: dict | None,
    cooldown_key: str | None,
    current_price_eur: float = 0.0,
    max_days: int = DEFAULT_CHANNEL_HISTORY_DAYS,
    now_ts: float | None = None,
) -> str:
    if not isinstance(state, dict) or not cooldown_key:
        return ""
    hist = state.get("channel_price_history")
    if not isinstance(hist, dict):
        return ""
    raw_entries = hist.get(cooldown_key)
    if not isinstance(raw_entries, list) or not raw_entries:
        return ""

    now = now_ts if now_ts is not None else time.time()
    cutoff = now - max(1, int(max_days)) * 86400
    prices = [
        round(to_float(e.get("p"), 0.0), 2)
        for e in raw_entries
        if isinstance(e, dict) and to_float(e.get("ts"), 0.0) >= cutoff and 0 < to_float(e.get("p"), 0.0) < 50000
    ]
    if not prices:
        return ""

    count = len(prices)
    min_p = min(prices)
    max_p = max(prices)
    cur = round(to_float(current_price_eur, 0.0), 2)

    if count == 1:
        if cur > 0 and cur < min_p - 0.01:
            return f"visto 1× a {min_p:.2f} € — hoje é o mais baixo"
        if cur > 0 and abs(cur - min_p) <= 0.01:
            return f"visto 1× ao mesmo preço ({min_p:.2f} €)"
        return f"visto 1× a {min_p:.2f} €"

    range_str = f"{min_p:.2f} €" if abs(max_p - min_p) <= 0.01 else f"{min_p:.2f} € – {max_p:.2f} €"
    if cur > 0 and cur < min_p - 0.01:
        return f"visto {count}× ({range_str}) — mais baixo registado"
    if cur > 0 and abs(cur - min_p) <= 0.01:
        return f"visto {count}× ({range_str}) — iguala o mínimo visto"
    return f"visto {count}× ({range_str})"


def get_cooldown_entry(entry) -> tuple[float, float | None]:
    if isinstance(entry, dict):
        ts = to_float(entry.get("ts"), 0.0)
        p = to_float(entry.get("price"), 0.0)
        return ts, (round(p, 2) if 0 < p < 50000 else None)
    ts = to_float(entry, 0.0)
    return ts, None


def make_cooldown_entry(now_ts: float, price_eur: float | None = None) -> dict:
    p = round(to_float(price_eur, 0.0), 2) if price_eur is not None else 0.0
    if 0 < p < 50000:
        return {"ts": int(now_ts), "price": p}
    return {"ts": int(now_ts)}


def is_cooldown_blocked(
    items_map: dict | None,
    key: str | None,
    current_price: float | None,
    drop_pct: float = 10.0,
    allow_extreme_drop: bool = False,
) -> tuple[bool, float | None]:
    if not isinstance(items_map, dict) or not key or key not in items_map:
        return False, None
    _ts, prev_price = get_cooldown_entry(items_map[key])
    cur = round(to_float(current_price, 0.0), 2) if current_price is not None else 0.0
    pct = max(1.0, min(90.0, to_float(drop_pct, 10.0)))
    if prev_price and cur > 0 and cur <= prev_price * (1.0 - pct / 100.0):
        # Guardrail against residual coupon/unit prices (e.g. 0.55–1.38 EUR on a 7–26 EUR item)
        if prev_price >= 5.0 and (cur < 2.0 or (not allow_extreme_drop and cur < prev_price * 0.25)):
            return True, prev_price
        return False, prev_price
    return True, prev_price


def record_recent_rejection(
    state: dict | None,
    channel_name: str,
    post_id: str,
    verdict: dict | None,
    stage: str,
    url: str = "",
) -> None:
    if not isinstance(state, dict) or not isinstance(verdict, dict):
        return
    rejs = state.setdefault("recent_rejections", [])
    if not isinstance(rejs, list):
        rejs = []
        state["recent_rejections"] = rejs

    promo = round(to_float(verdict.get("preco_promo_eur"), 0.0), 2)
    market = round(to_float(verdict.get("preco_mercado_habitual_eur"), 0.0), 2)
    disc = 0
    if promo > 0 and market > promo:
        disc = round(((market - promo) / market) * 100)
    elif verdict.get("desconto_real_pct"):
        disc = int(to_float(verdict.get("desconto_real_pct"), 0.0))

    entry = {
        "ts": int(time.time()),
        "channel": str(channel_name or "")[:40],
        "post_id": str(post_id or "")[:80],
        "produto": truncate_utf16(str(verdict.get("produto") or "Produto não identificado").strip(), 90),
        "promo": promo,
        "market": market,
        "disc": disc,
        "conf": str(verdict.get("confianca") or "baixa").strip().lower(),
        "stage": str(stage or "Etapa 1")[:50],
        "reason": truncate_utf16(str(verdict.get("justificacao") or "").strip(), 160),
        "url": normalize_http_url(url)[:220],
    }
    rejs.append(entry)
    if len(rejs) > MAX_RECENT_REJECTIONS:
        del rejs[:-MAX_RECENT_REJECTIONS]


def parse_watch_command_args(args_text: str) -> tuple[str, float | None]:
    raw = " ".join(str(args_text or "").split()).strip()
    if not raw:
        return "", None
    tokens = raw.split()
    max_price: float | None = None
    if len(tokens) >= 2:
        last = tokens[-1]
        m = re.match(r"^(?:<=|max[:=]?|ate[:=]?)?(\d+(?:[.,]\d{1,2})?)(?:€|eur)?$", last, re.IGNORECASE)
        if m:
            val = round(to_float(m.group(1), 0.0), 2)
            if 0 < val < 50000:
                max_price = val
                tokens = tokens[:-1]
    term = " ".join(tokens).strip()
    return term, max_price


def find_watchlist_match(text: str, watchlist: list[dict] | None) -> dict | None:
    if not text or not isinstance(watchlist, list) or not watchlist:
        return None
    norm_text = normalize_text(text)
    if not norm_text:
        return None
    for item in watchlist:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        if not term:
            continue
        toks = [t for t in re.findall(r"[a-z0-9]+", normalize_text(term)) if len(t) >= 2]
        if not toks:
            continue
        matched = True
        for tok in toks:
            if len(tok) <= 3:
                if not re.search(rf"\b{re.escape(tok)}\b", norm_text):
                    matched = False
                    break
            else:
                if tok not in norm_text:
                    matched = False
                    break
        if matched:
            return item
    return None


def should_notify_watchlist(verdict: dict, wl_match: dict | None, cfg: dict) -> bool:
    if not isinstance(verdict, dict) or not isinstance(wl_match, dict):
        return False
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    if promo <= 0:
        return False
    max_price_global = to_float(cfg.get("max_price_eur", 1500))
    if promo > max_price_global:
        return False

    market = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    real_disc_pct = 0
    if market > promo:
        savings = market - promo
        real_disc_pct = round((savings / market) * 100)
        verdict["poupanca_eur"] = round(savings, 2)
        verdict["desconto_real_pct"] = real_disc_pct

    target_max = to_float(wl_match.get("max_price"), 0.0)
    if target_max > 0 and promo <= target_max:
        return True

    wl_min_disc = to_float(cfg.get("watchlist_min_discount_pct", 15), 15.0)
    conf = str(verdict.get("confianca", "")).strip().lower()
    return conf == "alta" and market > promo and real_disc_pct >= wl_min_disc


def is_gemma_model(model_name: str) -> bool:
    return model_name.strip().lower().startswith("gemma")


EXTERNAL_LLM_PROVIDERS: dict[str, dict] = {
    "groq": {
        "label": "Groq",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "env_name": "GROQ_API_KEY",
        "timeout": 45,
        "default_cap": 95,
        "cap_cfg_key": "groq_daily_cap",
        "shared_cap": False,
    },
    "nvidia": {
        "label": "NVIDIA NIM",
        "endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "env_name": "NVIDIA_API_KEY",
        "timeout": 40,
        "default_cap": 200,
        "cap_cfg_key": "nvidia_daily_cap",
        "shared_cap": False,
    },
    "openrouter": {
        "label": "OpenRouter",
        "endpoint": "https://openrouter.ai/api/v1/chat/completions",
        "env_name": "OPENROUTER_API_KEY",
        "timeout": 40,
        "default_cap": 45,
        "cap_cfg_key": "openrouter_daily_cap",
        "shared_cap": True,
    },
    "sambanova": {
        "label": "SambaNova",
        "endpoint": "https://api.sambanova.ai/v1/chat/completions",
        "env_name": "SAMBANOVA_API_KEY",
        "timeout": 45,
        "default_cap": 20,
        "cap_cfg_key": "sambanova_daily_cap",
        "shared_cap": False,
    },
    "mistral": {
        "label": "Mistral AI",
        "endpoint": "https://api.mistral.ai/v1/chat/completions",
        "env_name": "MISTRAL_API_KEY",
        "timeout": 45,
        "default_cap": 200,
        "cap_cfg_key": "mistral_daily_cap",
        "shared_cap": True,
    },
    "requesty": {
        "label": "Requesty",
        "endpoint": "https://router.requesty.ai/v1/chat/completions",
        "env_name": "REQUESTY_API_KEY",
        "timeout": 45,
        "default_cap": 190,
        "cap_cfg_key": "requesty_daily_cap",
        "shared_cap": True,
    },
}


def get_external_llm_provider(model_name: str) -> str | None:
    low = str(model_name or "").strip().lower()
    for prov in EXTERNAL_LLM_PROVIDERS:
        if low.startswith(f"{prov}:"):
            return prov
    return None


def is_external_llm_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) is not None


def strip_external_llm_prefix(model_name: str) -> str:
    s = str(model_name or "").strip()
    prov = get_external_llm_provider(s)
    if prov:
        return s[len(prov) + 1 :].strip()
    return s


def get_external_llm_api_key(provider: str | None) -> str:
    if provider == "groq":
        return GROQ_API_KEY
    if provider == "nvidia":
        return NVIDIA_API_KEY
    if provider == "openrouter":
        return OPENROUTER_API_KEY
    if provider == "sambanova":
        return SAMBANOVA_API_KEY
    if provider == "mistral":
        return MISTRAL_API_KEY
    if provider == "requesty":
        return REQUESTY_API_KEY
    return ""


def has_external_llm_key(model_name: str) -> bool:
    prov = get_external_llm_provider(model_name)
    if not prov:
        return True
    return bool(get_external_llm_api_key(prov))


def is_groq_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "groq"


def is_nvidia_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "nvidia"


def is_openrouter_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "openrouter"


def is_sambanova_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "sambanova"


def is_mistral_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "mistral"


def is_requesty_model(model_name: str) -> bool:
    return get_external_llm_provider(model_name) == "requesty"


def _canonical_model_base(model_name: str) -> str:
    base = strip_external_llm_prefix(model_name).strip().lower()
    if "/" in base:
        base = base.rsplit("/", 1)[-1].strip()
    return base


EXTERNAL_VISION_MODEL_RE = re.compile(
    r"(?:[-_/]vl(?:[-_/\d]|$)|vision|pixtral|mistral-(?:small|medium|large)|ministral|"
    r"llava|internvl|gpt-4o|llama-4-(?:scout|maverick)|qwen[\d.]*-vl|nemotron[^/]*-vl|gemma-4-)",
    re.IGNORECASE,
)
MEDIA_90D_TEXT_RE = re.compile(
    r"(?:media\s*(?:de\s*)?(?:90|30|60|180)\s*(?:d|dias?)|preco\s+medio|precio\s+medio|"
    r"keepa|camelcamelcamel|historico\s+de\s+pre)",
    re.IGNORECASE,
)


def is_external_vision_model(model_name: str, cfg: dict | None = None) -> bool:
    if not is_external_llm_model(model_name):
        return False
    if not (cfg or {}).get("external_vision_enabled", True):
        return False
    raw_list = (cfg or {}).get("external_vision_models")
    if isinstance(raw_list, list):
        norm_target = str(model_name or "").strip().lower()
        return any(str(x).strip().lower() == norm_target for x in raw_list)
    raw_model = strip_external_llm_prefix(model_name)
    return bool(EXTERNAL_VISION_MODEL_RE.search(raw_model))


def _detect_image_mime(img_bytes: bytes) -> str:
    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if img_bytes.startswith(b"RIFF") and img_bytes[8:12] == b"WEBP":
        return "image/webp"
    if img_bytes.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def _extract_valid_media_90d(raw_val, promo_eur: float = 0.0) -> float:
    val = round(to_float(raw_val, 0.0), 2)
    if not (0 < val < 50000):
        return 0.0
    if promo_eur > 0 and val < promo_eur * 0.50:
        return 0.0
    return val


def strip_groq_prefix(model_name: str) -> str:
    return strip_external_llm_prefix(model_name)


def get_model_day_start_ts(model_name: str, ref_dt: datetime | None = None) -> float:
    return get_utc_day_start_ts(ref_dt) if is_external_llm_model(model_name) else get_gemini_day_start_ts(ref_dt)


def get_verifier_model_cap(model_name: str, fallback_set: set[str], cfg: dict | None) -> int:
    cfg_d = cfg if isinstance(cfg, dict) else {}
    prov = get_external_llm_provider(model_name)
    if prov:
        meta = EXTERNAL_LLM_PROVIDERS[prov]
        return int(cfg_d.get(meta["cap_cfg_key"], meta["default_cap"]))
    if model_name in fallback_set:
        return int(cfg_d.get("fallback_daily_cap", 300))
    return int(cfg_d.get("verifier_daily_cap", 16))


def get_provider_daily_usage_count(
    usage: dict | None,
    provider: str,
    ref_dt: datetime | None = None,
) -> int:
    if not isinstance(usage, dict) or provider not in EXTERNAL_LLM_PROVIDERS:
        return 0
    day_start = get_utc_day_start_ts(ref_dt)
    ref_end = ref_dt.timestamp() if ref_dt is not None else None
    total = 0
    for m_name, ts_list in usage.items():
        if get_external_llm_provider(m_name) != provider or not isinstance(ts_list, list):
            continue
        for t in ts_list:
            tv = to_float(t, 0.0)
            if tv >= day_start and (ref_end is None or tv <= ref_end):
                total += 1
    return total


def sanitize_search_query(query: str) -> str:
    q = SEARCH_OP_RE.sub(" ", query)
    q = BARE_SITE_RE.sub(" ", q)
    q = SEARCH_BOOL_RE.sub(" ", q)
    q = ASIN_TOKEN_RE.sub(" ", q)
    q = q.replace('"', " ")
    q = re.sub(r"\s+", " ", q).strip()
    return q or query.strip()


def is_unit_price_teaser_line(line: str) -> bool:
    stripped = unicodedata.normalize("NFKC", line).strip()
    if not stripped or "🔹" in stripped or "🔸" in stripped:
        return False
    if not UNIT_PRICE_TEASER_RE.search(stripped):
        return False
    remainder = UNIT_PRICE_TEASER_RE.sub(" ", stripped)
    rem_words = _clean_query_line(remainder)
    return len(rem_words) < 2


def is_availability_notice_line(line: str) -> bool:
    stripped = unicodedata.normalize("NFKC", line).strip()
    if not stripped or "🔹" in stripped or "🔸" in stripped:
        return False
    if not AVAILABILITY_NOTICE_RE.search(stripped):
        return False
    remainder = AVAILABILITY_NOTICE_RE.sub(" ", stripped)
    rem_words = [
        w
        for w in _clean_query_line(remainder)
        if normalize_text(w) not in (AVAILABILITY_NOISE_WORDS | FP_STOPWORDS)
    ]
    return len(rem_words) < 2


def is_clickbait_teaser_line(line: str) -> bool:
    stripped = unicodedata.normalize("NFKC", line).strip()
    if not stripped or "🔹" in stripped or "🔸" in stripped:
        return False
    if not CLICKBAIT_TEASER_RE.search(stripped):
        return False
    remainder = CLICKBAIT_TEASER_RE.sub(" ", stripped)
    cb_noise = FP_STOPWORDS | AVAILABILITY_NOISE_WORDS | {
        "isto", "isso", "este", "esta", "aqui", "ja", "mesmo", "muito", "super", "mega",
        "bruto", "rapido", "o", "a", "os", "as", "e", "y", "mas", "pero", "se", "so", "por",
        "natal", "navidad", "hoje", "hoy", "ela", "ele", "oferecer", "sao", "com",
        "achado", "descida", "queda", "baixa", "whaat", "what", "uau", "wow",
        "anos", "meses", "tempos", "ultimos", "chega", "tempo", "grande", "praticamente",
        "ao", "xs", "xxs", "s", "m", "l", "xl", "xxl", "cavalinho", "sai",
    }
    rem_words = []
    for w in _clean_query_line(remainder):
        nw = normalize_text(w)
        if not nw or nw in cb_noise or UNIT_OR_YEAR_RE.match(nw):
            continue
        rem_words.append(w)
    # Keep line if a strong non-unit alphanumeric model code remains (e.g. "WH-1000XM5")
    if any(any(ch.isdigit() for ch in w) for w in rem_words):
        return False
    return len(rem_words) < 2


def is_non_product_line(line: str) -> bool:
    stripped = unicodedata.normalize("NFKC", line).strip()
    if not stripped:
        return True
    if BOT_META_LINE_RE.match(stripped):
        return True
    if "🔹" in stripped or "🔸" in stripped:
        after_marker = re.split(r"[🔹🔸]", stripped, maxsplit=1)[1].strip()
        if not after_marker:
            return True
        if (
            INFO_NOTICE_LINE_RE.search(after_marker)
            or is_availability_notice_line(after_marker)
            or is_clickbait_teaser_line(after_marker)
            or is_unit_price_teaser_line(after_marker)
        ):
            return True
        return False
    if INFO_NOTICE_LINE_RE.search(stripped):
        return True
    if is_availability_notice_line(stripped):
        return True
    if is_clickbait_teaser_line(stripped):
        return True
    return is_unit_price_teaser_line(stripped)


LEADING_SIZE_OR_UNIT_PREFIX_RE = re.compile(
    r"^\s*(?:no\s+(?:xxs|xs|s|m|l|xl|xxl)\b|unid\.?\b|un\.?\b)\s*",
    re.IGNORECASE,
)
LOW_SIGNAL_QUERY_NOISE = (
    FP_STOPWORDS
    | AVAILABILITY_NOISE_WORDS
    | frozenset(
        {
            "preco", "precio", "portugal", "espanha", "espana", "achado", "descida",
            "queda", "baixa", "whaat", "what", "uau", "wow", "bruto", "mega", "super",
            "grande", "anos", "meses", "tempos", "ultimos", "ultima", "ultimas",
            "chega", "tempo", "natal", "navidad", "hoje", "hoy", "agora", "ahora",
            "antes", "praticamente", "ao", "xs", "xxs", "s", "m", "l", "xl", "xxl",
            "un", "unid", "unidade", "unidades", "este", "esta", "isto", "isso",
            "tivesse", "custava", "dobro", "costas", "maca", "cavalinho", "sai",
        }
    )
)


def is_low_signal_search_query(query: str) -> bool:
    raw_q = _clean_shopping_query(query or "")
    stripped_q = CLICKBAIT_TEASER_RE.sub(" ", AVAILABILITY_NOTICE_RE.sub(" ", raw_q))
    clean = normalize_text(stripped_q)
    tokens = [tok for tok in re.findall(r"[a-z0-9]+", clean) if tok]
    if not tokens:
        return True
    meaningful = [
        tok
        for tok in tokens
        if len(tok) >= 2
        and tok not in LOW_SIGNAL_QUERY_NOISE
        and not UNIT_OR_YEAR_RE.match(tok)
        and not tok.isdigit()
    ]
    has_alnum_model = any(
        any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok) and len(tok) >= 3
        for tok in meaningful
    )
    has_numeric_model = any(
        tok.isdigit() and 4 <= len(tok) <= 6 and not (2015 <= int(tok) <= 2030)
        for tok in tokens
    )
    if (has_alnum_model or has_numeric_model) and len(meaningful) >= 1:
        return False
    return len(meaningful) < 2


def _clean_query_line(line: str) -> list[str]:
    s = unicodedata.normalize("NFKC", line).replace("\u2139", " ").replace("\ufe0f", "")
    s = BOT_ALERT_PREFIX_RE.sub("", s)
    s = SINGLE_UNIT_PAREN_RE.sub(" ", s)
    s = URL_RE.sub(" ", s)
    s = HASHTAG_RE.sub(" ", s)
    s = TEMP_VOTE_RE.sub(" ", s)
    s = PAREN_PROMO_RE.sub(" ", s)
    s = UNIT_PRICE_TEASER_RE.sub(" ", s)
    s = PRICE_PHRASE_RE.sub(" ", s)
    s = PCT_RE.sub(" ", s)
    s = PROMO_BOILERPLATE_RE.sub(" ", s)
    s = LEADING_SIZE_OR_UNIT_PREFIX_RE.sub(" ", s)
    s = re.sub(r"[^\w\s\-'.+/]", " ", s).replace("_", " ")
    s = re.sub(r"(?:^|\s)[.\-+/']+(?=\s|$)", " ", s)
    words = [w.strip(".-+/") for w in s.split()]
    words = [w for w in words if w and not PROMO_ONLY_LINE_RE.match(w)]
    return words


def _extract_product_words(post_text: str, min_first_line_words: int = 3) -> list[str]:
    product_lines = [
        raw_line.strip()
        for raw_line in post_text.splitlines()
        if raw_line.strip() and not is_non_product_line(raw_line)
    ]

    # Priority 1: explicit product lines marked with 🔹 or 🔸
    marked_lines = [ln for ln in product_lines if ("🔹" in ln or "🔸" in ln)]
    if marked_lines:
        marked_words: list[str] = []
        for line in marked_lines:
            after_marker = re.split(r"[🔹🔸]", line, maxsplit=1)[1].strip()
            words = _clean_query_line(after_marker)
            if words:
                marked_words.extend(words)
                if len(marked_words) >= min_first_line_words and not is_low_signal_search_query(" ".join(marked_words)):
                    return marked_words
        if len(marked_words) >= 2 and not is_low_signal_search_query(" ".join(marked_words)):
            return marked_words

    # Priority 2: remaining product lines (skip low-signal teaser lines when real product lines follow)
    collected: list[str] = []
    fallback_low_signal: list[str] = []
    for line in product_lines:
        candidate_line = re.split(r"[🔹🔸]", line, maxsplit=1)[1].strip() if ("🔹" in line or "🔸" in line) else line
        words = _clean_query_line(candidate_line)
        if not words:
            continue
        if not collected:
            if is_low_signal_search_query(" ".join(words)):
                if not fallback_low_signal:
                    fallback_low_signal = words
                continue
            collected.extend(words)
            if len(collected) >= min_first_line_words:
                break
        else:
            if is_low_signal_search_query(" ".join(words)):
                continue
            collected.extend(words)
            break

    if not collected and fallback_low_signal:
        collected = fallback_low_signal

    if not collected and product_lines:
        collected = _clean_query_line(" ".join(product_lines))

    if not collected:
        collected = _clean_query_line(post_text)

    return collected


def build_search_queries(post_text: str) -> tuple[str, str]:
    collected = _extract_product_words(post_text, min_first_line_words=3)

    if not collected:
        fallback_clean = re.sub(r"[^\w\s\-]", " ", URL_RE.sub(" ", post_text))
        collected = [w for w in fallback_clean.split() if w][:8]

    primary_words = collected[:10]
    primary_core = " ".join(primary_words).strip()
    primary = sanitize_search_query(f"{primary_core} preço Portugal Espanha") if primary_core else ""

    short = ""
    if len(primary_words) > 5:
        short_core = " ".join(primary_words[:5]).strip()
        short = sanitize_search_query(f"{short_core} preço")

    return primary, short


def build_base_search_query(post_text: str) -> str:
    collected = _extract_product_words(post_text, min_first_line_words=3)
    if not collected:
        return ""
    primary_words = collected[:10]
    norm_words = [normalize_text(w).strip(".-+/'") for w in primary_words]
    base_words: list[str] = []

    for i, w in enumerate(primary_words):
        nw = norm_words[i]
        if not nw:
            continue
        if PACK_TOKEN_RE.match(nw):
            continue
        if re.match(r"^\d+(?:[.,]\d+)?$", nw):
            prev_nw = norm_words[i - 1] if i > 0 else ""
            next_nw = norm_words[i + 1] if i + 1 < len(norm_words) else ""
            if next_nw in CONSUMABLE_UNIT_NOUNS or prev_nw in PACK_PREFIX_WORDS:
                continue
            if len(nw) >= 3 and nw.isdigit() and not (2015 <= int(nw) <= 2030):
                # Large pure number combined with any consumable noun elsewhere in the title
                if any(tok in CONSUMABLE_UNIT_NOUNS for tok in norm_words):
                    continue
        base_words.append(w)

    # Remove dangling connectors at the end
    while base_words and normalize_text(base_words[-1]) in ("de", "da", "do", "com", "con", "em", "en", "para", "por"):
        base_words.pop()

    if len(base_words) < 2 or base_words == primary_words:
        return ""

    primary_q, _ = build_search_queries(post_text)
    base_q = sanitize_search_query(f"{' '.join(base_words[:8])} preço Portugal Espanha")
    if not base_q or base_q.lower() == primary_q.lower():
        return ""
    return base_q


def extract_promo_price_eur(text: str) -> float | None:
    non_teaser_lines = [
        ln for ln in text.splitlines() if ln.strip() and not is_unit_price_teaser_line(ln)
    ]
    source_text = "\n".join(non_teaser_lines) if non_teaser_lines else text
    cleaned_text = INLINE_UNIT_MONEY_RE.sub(" ", source_text)
    cleaned_text = NON_PROMO_MONEY_RE.sub(" ", cleaned_text)

    prices: list[float] = []
    for m in PRICE_RE.findall(cleaned_text):
        num = to_float(m, -1.0)
        if 0.5 <= num < 50000:
            prices.append(round(num, 2))
    if not prices:
        for fallback_txt in (source_text, text):
            for m in PRICE_RE.findall(fallback_txt):
                num = to_float(m, -1.0)
                if 0.5 <= num < 50000:
                    prices.append(round(num, 2))
            if prices:
                break
    if not prices:
        return None
    uniq = sorted(set(prices))
    # Drop residual coupon/discount/unit-price outliers (< 2.50 EUR and < 25% of the next price >= 5 EUR)
    while len(uniq) >= 2 and uniq[0] < 2.50 and uniq[1] >= 5.0 and uniq[0] < uniq[1] * 0.25:
        uniq.pop(0)
    return uniq[0]


def extract_product_fingerprint(post_text: str) -> dict:
    collected = _extract_product_words(post_text, min_first_line_words=4)

    tokens: list[str] = []
    codes: list[str] = []
    strong_codes: list[str] = []

    for w in collected[:14]:
        norm = normalize_text(w).strip(".-+/'")
        if len(norm) < 2 or norm in FP_STOPWORDS:
            continue
        if norm not in tokens:
            tokens.append(norm)
        has_digit = any(ch.isdigit() for ch in norm)
        if has_digit and len(norm) >= 3:
            if norm not in codes:
                codes.append(norm)
            if len(norm) >= 4 and not UNIT_OR_YEAR_RE.match(norm):
                if norm not in strong_codes:
                    strong_codes.append(norm)

    return {
        "tokens": tokens[:12],
        "codes": codes[:6],
        "strong_codes": strong_codes[:4],
        "price": extract_promo_price_eur(post_text),
    }


def _extract_unit_specs(codes: set[str]) -> dict[str, set[float]]:
    specs: dict[str, set[float]] = {}
    unit_groups = {
        "ml": ("vol", 1.0),
        "cl": ("vol", 10.0),
        "dl": ("vol", 100.0),
        "l": ("vol", 1000.0),
        "mg": ("mass", 0.001),
        "g": ("mass", 1.0),
        "kg": ("mass", 1000.0),
        "gb": ("mem", 1.0),
        "tb": ("mem", 1024.0),
        "w": ("power", 1.0),
        "mah": ("battery", 1.0),
        "hz": ("freq", 1.0),
        "un": ("qty", 1.0),
        "pcs": ("qty", 1.0),
    }
    for code in codes:
        m = UNIT_CAPACITY_RE.match(code)
        if not m:
            continue
        val = to_float(m.group(1), -1.0)
        unit = m.group(2).lower()
        if val <= 0 or unit not in unit_groups:
            continue
        grp, mult = unit_groups[unit]
        specs.setdefault(grp, set()).add(round(val * mult, 3))
    return specs


def _has_conflicting_specs(codes_a: set[str], codes_b: set[str]) -> bool:
    if not codes_a or not codes_b:
        return False
    specs_a = _extract_unit_specs(codes_a)
    specs_b = _extract_unit_specs(codes_b)
    for grp in set(specs_a) & set(specs_b):
        if specs_a[grp].isdisjoint(specs_b[grp]):
            return True
    return False


def build_verdict_fingerprint(verdict: dict) -> dict:
    produto = str(verdict.get("produto", "")).strip()
    fp = extract_product_fingerprint(produto)
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    if promo > 0:
        fp["price"] = round(promo, 2)
    return fp


def find_duplicate_fingerprint(fp: dict, seen_fps: list[dict]) -> dict | None:
    tok_a = set(fp.get("tokens", []))
    strong_a = set(fp.get("strong_codes", []))
    if len(tok_a) < 2 or (len(tok_a) < 3 and not strong_a):
        return None
    codes_a = set(fp.get("codes", []))
    price_a = fp.get("price")

    for prev in seen_fps:
        if not isinstance(prev, dict):
            continue
        tok_b = set(prev.get("tokens", []))
        strong_b = set(prev.get("strong_codes", []))
        if len(tok_b) < 2 or (len(tok_b) < 3 and not strong_b):
            continue

        if strong_a and strong_b and strong_a.isdisjoint(strong_b):
            continue

        codes_b = set(prev.get("codes", []))
        if _has_conflicting_specs(codes_a, codes_b):
            continue

        price_b = prev.get("price")
        if (
            isinstance(price_a, (int, float))
            and isinstance(price_b, (int, float))
            and price_a > 0
            and price_b > 0
            and price_a < price_b * 0.90
        ):
            continue

        inter = tok_a & tok_b
        if len(inter) < 2:
            continue
        union = tok_a | tok_b
        jaccard = len(inter) / len(union)
        overlap = len(inter) / min(len(tok_a), len(tok_b))

        if (
            (len(inter) >= 3 and jaccard >= 0.65)
            or (len(inter) >= 4 and overlap >= 0.75)
            or (bool(strong_a & strong_b) and len(inter) >= 2)
        ):
            return prev

    return None


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, max_units: int, suffix: str = "…") -> str:
    if max_units <= 0:
        return ""
    if utf16_len(text) <= max_units:
        return text
    suffix_units = utf16_len(suffix)
    limit = max(0, max_units - suffix_units)
    out: list[str] = []
    used = 0
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if used + ch_units > limit:
            break
        out.append(ch)
        used += ch_units
    return "".join(out).rstrip() + suffix


_TRAILING_CONNECTOR_RE = re.compile(
    r"(?:\s+(?:a|o|os|as|e|ou|de|da|do|das|dos|em|na|no|nas|nos|com|por|para|que|um|uma|ao|à|às|aos))+$",
    re.IGNORECASE,
)


def truncate_smart_utf16(text: str, max_units: int, suffix: str = "…") -> str:
    """Corta respeitando fim de frase ou fronteira de palavra sem partir palavras a meio."""
    s = str(text or "").strip()
    if max_units <= 0 or not s:
        return ""
    if utf16_len(s) <= max_units:
        return s

    # Take raw prefix fitting strictly within max_units
    prefix_chars: list[str] = []
    used = 0
    for ch in s:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if used + ch_units > max_units:
            break
        prefix_chars.append(ch)
        used += ch_units
    prefix = "".join(prefix_chars)

    # 1. Prefer a complete sentence boundary (., !, ?) when it preserves >= 55% of the budget
    min_sentence_units = max(40, int(max_units * 0.55))
    best_sent = ""
    for m in re.finditer(r"[.!?](?=\s|$)", prefix):
        end_idx = m.end()
        if m.group(0) == ".":
            prev_ch = prefix[m.start() - 1] if m.start() > 0 else ""
            next_ch = s[end_idx] if end_idx < len(s) else ""
            # Avoid cutting inside decimals (12.71) or short abbreviations (un., ex.)
            if prev_ch.isdigit() and next_ch.isdigit():
                continue
            prev_word = re.search(r"([A-Za-zÀ-ÿ]+)\.$", prefix[:end_idx])
            if prev_word and prev_word.group(1).lower() in ("un", "ex", "min", "max", "approx", "aprox", "p", "n", "vs"):
                continue
        cand = prefix[:end_idx].rstrip()
        if utf16_len(cand) >= min_sentence_units:
            best_sent = cand
    if best_sent:
        return best_sent

    # 2. Fall back to last word boundary within (max_units - suffix_len)
    suffix_units = utf16_len(suffix)
    limit = max(0, max_units - suffix_units)
    word_chars: list[str] = []
    used_w = 0
    for ch in s:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if used_w + ch_units > limit:
            break
        word_chars.append(ch)
        used_w += ch_units
    raw_cut = "".join(word_chars)

    # If the very next char in s is already whitespace, we didn't split a word
    next_idx = len(raw_cut)
    if next_idx < len(s) and not s[next_idx].isspace():
        last_sp = max(raw_cut.rfind(" "), raw_cut.rfind("\n"))
        if last_sp >= max(10, int(len(raw_cut) * 0.45)):
            raw_cut = raw_cut[:last_sp]

    cleaned = raw_cut.rstrip(" ,;:-–—(/")
    trimmed = _TRAILING_CONNECTOR_RE.sub("", cleaned).rstrip(" ,;:-–—(/")
    if trimmed and utf16_len(trimmed) >= max(20, int(limit * 0.45)):
        cleaned = trimmed
    if not cleaned:
        return truncate_utf16(s, max_units, suffix=suffix)
    return cleaned + suffix


BARE_DOMAIN_TLD_RE = re.compile(
    r"(?<![/@\w])([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)"
    r"\.((?:co|com|org|net)\.[a-z]{2}|pt|es|com|eu|de|fr|it|nl|be|uk|net|org|io|shop|store|tv|me|gg)\b",
    re.IGNORECASE,
)


def _neutralize_bare_domains(text: str) -> str:
    """Insere ZWSP antes dos pontos em domínios soltos para impedir o Telegram de criar links falsos para a homepage."""
    s = str(text or "")
    if not s or "." not in s:
        return s
    return BARE_DOMAIN_TLD_RE.sub(lambda m: m.group(0).replace(".", "​."), s)


def _esc_tg_text(text: str) -> str:
    return html.escape(_neutralize_bare_domains(text))


def get_run_url() -> str:
    gh_server = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/")
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip("/")
    gh_run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if gh_server and gh_repo:
        if gh_run_id:
            return f"{gh_server}/{gh_repo}/actions/runs/{gh_run_id}"
        return f"{gh_server}/{gh_repo}/actions"
    return ""


def normalize_http_url(url: str) -> str:
    if not url:
        return ""
    s = url.strip()
    low = s.lower()
    if low.startswith("https://"):
        return "https://" + s[8:]
    if low.startswith("http://"):
        return "http://" + s[7:]
    return s


def _valid_http_url(url: str) -> bool:
    return bool(url) and url.strip().lower().startswith(("http://", "https://"))


def unwrap_affiliate_url(url: str) -> str:
    cur = normalize_http_url(url)
    if not _valid_http_url(cur):
        return cur
    for _ in range(2):
        changed = False
        try:
            parsed = urlparse(cur)
            qs = parse_qs(parsed.query)
            for param in AFFILIATE_REDIRECT_PARAMS:
                vals = qs.get(param)
                if vals:
                    candidate = normalize_http_url(unquote(vals[0]))
                    if _valid_http_url(candidate) and candidate != cur:
                        cur = candidate
                        changed = True
                        break
        except Exception:
            break
        if not changed:
            break
    return cur


def build_tg_keyboard(
    deal_url: str = "",
    tg_url: str = "",
    run_url: str = "",
    is_error: bool = False,
) -> dict | None:
    rows: list[list[dict]] = []
    row1: list[dict] = []
    deal_url = normalize_http_url(deal_url)
    tg_url = normalize_http_url(tg_url)
    run_url = normalize_http_url(run_url)
    if _valid_http_url(deal_url):
        label = "Ver log" if is_error else "Abrir oferta"
        row1.append({"text": label, "url": deal_url})
    if _valid_http_url(tg_url):
        row1.append({"text": "Ver post", "url": tg_url})
    if row1:
        rows.append(row1)
    if _valid_http_url(run_url) and run_url != deal_url:
        rows.append([{"text": "Ver log", "url": run_url}])
    return {"inline_keyboard": rows} if rows else None


def _is_valid_image_bytes(data: bytes | None) -> bool:
    if not isinstance(data, (bytes, bytearray)):
        return False
    if len(data) < 100 or len(data) > 10 * 1024 * 1024:
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        or data.startswith(b"GIF8")
    )


def _image_upload_meta(img_bytes: bytes) -> tuple[str, str]:
    mime = _detect_image_mime(img_bytes)
    ext_map = {
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/jpeg": "jpg",
    }
    ext = ext_map.get(mime, "jpg")
    return f"oferta.{ext}", mime


def send_telegram(
    http: httpx.Client,
    html_text: str,
    image_bytes: bytes | None = None,
    deal_url: str = "",
    tg_url: str = "",
    run_url: str = "",
    is_error: bool = False,
    chat_id: str | int | None = None,
    reply_to_message_id: int | None = None,
    image_url: str = "",
) -> None:
    api_base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    target_chat_id = str(chat_id) if chat_id is not None else TELEGRAM_CHAT_ID
    reply_markup = build_tg_keyboard(deal_url, tg_url, run_url, is_error=is_error)
    reply_params = (
        {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True}
        if reply_to_message_id
        else None
    )
    tg_headers = {"Connection": "close"}
    clean_img_url = normalize_http_url(image_url) if _valid_http_url(image_url) else ""

    if image_bytes and _is_valid_image_bytes(image_bytes):
        data: dict = {
            "chat_id": target_chat_id,
            "caption": html_text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        if reply_params:
            data["reply_parameters"] = json.dumps(reply_params, ensure_ascii=False)

        fname, mime = _image_upload_meta(image_bytes)
        photo_rejected_4xx = False
        for attempt in range(3):
            try:
                resp = http.post(
                    f"{api_base}/sendPhoto",
                    data=data,
                    files={"photo": (fname, image_bytes, mime)},
                    headers=tg_headers,
                    timeout=25,
                )
                if resp.status_code == 200:
                    return
                if resp.status_code == 429 or resp.status_code >= 500:
                    log.warning(
                        "sendPhoto devolveu %d na tentativa %d/3 (%s).",
                        resp.status_code,
                        attempt + 1,
                        resp.text[:160],
                    )
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                else:
                    photo_rejected_4xx = True
                    log.warning(
                        "sendPhoto devolveu %d (%s)%s.",
                        resp.status_code,
                        resp.text[:200],
                        " — a tentar por URL direto" if clean_img_url else " — a recuar para sendMessage",
                    )
                    break
            except Exception as exc:
                log.warning(
                    "Erro em sendPhoto na tentativa %d/3 (%s)%s",
                    attempt + 1,
                    exc,
                    " — a repetir..." if attempt < 2 else " — a recuar para sendMessage.",
                )
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue

        if clean_img_url and (photo_rejected_4xx or True):
            url_payload: dict = {
                "chat_id": target_chat_id,
                "photo": clean_img_url,
                "caption": html_text,
                "parse_mode": "HTML",
            }
            if reply_markup:
                url_payload["reply_markup"] = reply_markup
            if reply_params:
                url_payload["reply_parameters"] = reply_params
            try:
                resp_u = http.post(
                    f"{api_base}/sendPhoto",
                    json=url_payload,
                    headers=tg_headers,
                    timeout=20,
                )
                if resp_u.status_code == 200:
                    return
                log.warning(
                    "sendPhoto por URL devolveu %d (%s) — a recuar para sendMessage.",
                    resp_u.status_code,
                    resp_u.text[:160],
                )
            except Exception as exc:
                log.warning("Erro em sendPhoto por URL (%s) — a recuar para sendMessage.", exc)
    elif clean_img_url:
        url_payload_only: dict = {
            "chat_id": target_chat_id,
            "photo": clean_img_url,
            "caption": html_text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            url_payload_only["reply_markup"] = reply_markup
        if reply_params:
            url_payload_only["reply_parameters"] = reply_params
        try:
            resp_u2 = http.post(
                f"{api_base}/sendPhoto",
                json=url_payload_only,
                headers=tg_headers,
                timeout=20,
            )
            if resp_u2.status_code == 200:
                return
        except Exception:
            pass

    payload: dict = {
        "chat_id": target_chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_params:
        payload["reply_parameters"] = reply_params

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            resp = http.post(
                f"{api_base}/sendMessage",
                json=payload,
                headers=tg_headers,
                timeout=20,
            )
            if resp.status_code == 200:
                return
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt == 0:
                time.sleep(1.5)
                continue
            raise RuntimeError(f"Telegram API erro {resp.status_code}: {resp.text[:300]}")
        except RuntimeError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.0)
                continue
    raise RuntimeError(f"Telegram API sendMessage falhou: {last_exc}")


def send_telegram_document(
    http: httpx.Client,
    filename: str,
    file_bytes: bytes,
    caption_html: str = "",
    chat_id: str | int | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    api_base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    target_chat_id = str(chat_id) if chat_id is not None else TELEGRAM_CHAT_ID
    data: dict = {
        "chat_id": target_chat_id,
    }
    if caption_html:
        data["caption"] = truncate_utf16(caption_html, 1000)
        data["parse_mode"] = "HTML"
    if reply_to_message_id:
        data["reply_parameters"] = json.dumps(
            {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True},
            ensure_ascii=False,
        )

    payload_bytes = file_bytes
    if len(payload_bytes) > MAX_TG_DOCUMENT_BYTES:
        notice = b"[... inicio truncado por exceder o limite de 45 MB do Telegram ...]\n"
        payload_bytes = notice + payload_bytes[-(MAX_TG_DOCUMENT_BYTES - len(notice)) :]

    resp = http.post(
        f"{api_base}/sendDocument",
        data=data,
        files={"document": (filename, payload_bytes, "text/plain; charset=utf-8")},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendDocument erro {resp.status_code}: {resp.text[:300]}")


def get_allowed_admin_ids(cfg: dict) -> set[str]:
    allowed: set[str] = set()
    if TELEGRAM_ADMIN_USER_ID:
        for tok in re.split(r"[,;\s]+", TELEGRAM_ADMIN_USER_ID):
            tok = tok.strip()
            if tok.isdigit():
                allowed.add(tok)
    raw_cfg = cfg.get("admin_user_ids")
    if isinstance(raw_cfg, list):
        for item in raw_cfg:
            s = str(item).strip()
            if s.isdigit():
                allowed.add(s)
    if not allowed and TELEGRAM_CHAT_ID.isdigit():
        allowed.add(TELEGRAM_CHAT_ID)
    return allowed


def fetch_telegram_updates(http: httpx.Client, offset: int) -> list[dict]:
    api_base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    params: dict = {
        "timeout": 0,
        "limit": 20,
        "allowed_updates": json.dumps(["message"]),
    }
    if offset > 0:
        params["offset"] = offset
    for attempt in range(2):
        try:
            resp = http.get(
                f"{api_base}/getUpdates",
                params=params,
                headers={"Connection": "close"},
                timeout=15,
            )
            if resp.status_code == 409:
                log.warning(
                    "Telegram getUpdates devolveu 409 Conflict (existe um webhook ativo neste bot — remove-o com deleteWebhook)."
                )
                return []
            if resp.status_code != 200:
                log.warning("Telegram getUpdates erro %d: %s", resp.status_code, resp.text[:200])
                return []
            data = resp.json()
            if not data.get("ok"):
                return []
            result = data.get("result")
            return result if isinstance(result, list) else []
        except Exception as exc:
            if attempt == 0:
                time.sleep(1.0)
                continue
            log.warning("Falha ao ler getUpdates do Telegram: %s", exc)
            return []
    return []


def fetch_telegram_file_bytes(http: httpx.Client, file_id: str) -> bytes | None:
    if not file_id:
        return None
    api_base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    try:
        resp = http.get(f"{api_base}/getFile", params={"file_id": file_id}, timeout=10)
        if resp.status_code != 200:
            return None
        info = resp.json().get("result") or {}
        file_path = str(info.get("file_path", "")).strip()
        file_size = int(info.get("file_size", 0) or 0)
        if not file_path or file_size > 8 * 1024 * 1024:
            return None
        fresp = http.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}",
            timeout=15,
        )
        if fresp.status_code == 200:
            return fresp.content
    except Exception as exc:
        log.warning("Falha ao descarregar imagem do Telegram (%s): %s", file_id, exc)
    return None


def _is_github_actions_log_url(url: str) -> bool:
    low = (url or "").lower()
    return "github.com/" in low and "/actions" in low


def _utf16_offset_to_py_index(text: str, utf16_offset: int) -> int:
    if utf16_offset <= 0:
        return 0
    units = 0
    for idx, ch in enumerate(text):
        if units >= utf16_offset:
            return idx
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def extract_urls_from_tg_message(msg: dict) -> list[str]:
    found: list[str] = []

    def _add(raw_url: str) -> None:
        if not raw_url:
            return
        cleaned = normalize_http_url(raw_url.rstrip(".,);]>"))
        if _valid_http_url(cleaned) and not _is_github_actions_log_url(cleaned) and cleaned not in found:
            found.append(cleaned)

    # 1. Prioritize inline keyboard deal buttons ("Abrir oferta", "Comprar", etc.)
    rm = msg.get("reply_markup")
    if isinstance(rm, dict):
        kb = rm.get("inline_keyboard")
        if isinstance(kb, list):
            primary_btns: list[str] = []
            secondary_btns: list[str] = []
            for row in kb:
                if not isinstance(row, list):
                    continue
                for btn in row:
                    if not isinstance(btn, dict) or not btn.get("url"):
                        continue
                    b_txt = normalize_text(str(btn.get("text") or ""))
                    b_url = str(btn["url"])
                    if "ver log" in b_txt or _is_github_actions_log_url(b_url):
                        continue
                    if any(tok in b_txt for tok in ("abrir oferta", "ver oferta", "comprar", "ir al chollo", "oferta")):
                        primary_btns.append(b_url)
                    elif "ver post" not in b_txt:
                        secondary_btns.append(b_url)
            for u in primary_btns + secondary_btns:
                _add(u)

    # 2. Inline text_link entities (skipping "Lojas pesquisadas:" lines on bot alert cards)
    for txt_key, ent_key in (("text", "entities"), ("caption", "caption_entities")):
        body_txt = str(msg.get(txt_key) or "")
        entities = msg.get(ent_key)
        if not isinstance(entities, list):
            continue
        for ent in entities:
            if not isinstance(ent, dict) or ent.get("type") != "text_link":
                continue
            off = int(ent.get("offset", 0) or 0)
            if body_txt:
                py_idx = _utf16_offset_to_py_index(body_txt, off)
                line_start = body_txt.rfind("\n", 0, py_idx) + 1
                line_end = body_txt.find("\n", py_idx)
                line_txt = body_txt[line_start : (line_end if line_end != -1 else len(body_txt))]
                if re.match(r"^\s*(?:Lojas\s+pesquisadas|Mais\s+barato\s+na\s+Amazon\s+EU|Alternativa\(s\)|Na\s+Vinted|Mesmo\s+artigo)\s*:", line_txt, re.IGNORECASE):
                    continue
            _add(str(ent.get("url", "")))

    full_text = f"{msg.get('text', '')}\n{msg.get('caption', '')}"
    for m in URL_RE.findall(full_text):
        _add(m)

    return found


def pick_manual_deal_url(urls: list[str]) -> str:
    non_tg = [
        u
        for u in urls
        if "t.me/" not in u.lower()
        and not is_image_url(u)
        and not _is_github_actions_log_url(u)
    ]
    if not non_tg:
        return ""
    ignore_home = ("dezcontos.pt", "portugalgeek.pt", "ainanas.", "boacena.pt", "querespoupar.com", "osegredodapoupanca.", "chollometro.com", "s.chollo.to")
    preferred = next(
        (
            u
            for u in non_tg
            if not any(dom in u.lower() for dom in ignore_home)
            and not is_non_product_url_key(urlparse(u).path)
        ),
        None,
    )
    if preferred:
        return preferred
    non_cat = next((u for u in non_tg if not is_non_product_url_key(urlparse(u).path)), None)
    return non_cat or non_tg[0]


def _extract_store_links_from_bot_msg(msg: dict) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for txt_key, ent_key in (("text", "entities"), ("caption", "caption_entities")):
        body_txt = str(msg.get(txt_key) or "")
        entities = msg.get(ent_key)
        if not body_txt or not isinstance(entities, list):
            continue
        for ent in entities:
            if not isinstance(ent, dict) or ent.get("type") != "text_link":
                continue
            off = int(ent.get("offset", 0) or 0)
            length = int(ent.get("length", 0) or 0)
            py_start = _utf16_offset_to_py_index(body_txt, off)
            py_end = _utf16_offset_to_py_index(body_txt, off + length)
            line_start = body_txt.rfind("\n", 0, py_start) + 1
            line_end = body_txt.find("\n", py_start)
            line_txt = body_txt[line_start : (line_end if line_end != -1 else len(body_txt))]
            if not re.match(r"^\s*Lojas\s+pesquisadas\s*:", line_txt, re.IGNORECASE):
                continue
            url = unwrap_direct_store_url(str(ent.get("url") or "").strip())
            label = body_txt[py_start:py_end].strip() or urlparse(url).netloc.removeprefix("www.")
            if _valid_http_url(url) and url not in seen:
                seen.add(url)
                out.append({"label": truncate_utf16(label, 28), "url": url})
    return out[:5]


def parse_own_approved_channel_alert(msg: dict, raw_text: str) -> dict | None:
    """Deteta e extrai dados de um alerta '✅ COMPENSA' ou '🔥 IMPERDÍVEL' já auditado pelo próprio canal."""
    if not raw_text:
        return None
    raw_text = raw_text.replace("\u200b", "")
    lines = [ln.strip() for ln in raw_text.splitlines()]
    non_empty = [ln for ln in lines if ln]
    if not non_empty:
        return None

    first = non_empty[0]
    if not re.match(r"^\s*(?:✅|🔥)?\s*(?:COMPENSA|IMPERD[ÍI]VEL)\s*[—–\-:]\s*", first, re.IGNORECASE):
        return None
    is_super_header = bool(re.match(r"^\s*🔥?\s*IMPERD[ÍI]VEL\s*[—–\-:]\s*", first, re.IGNORECASE))

    origin = msg.get("forward_origin")
    fwd_chat = (
        (origin.get("chat") or origin.get("sender_chat"))
        if isinstance(origin, dict)
        else msg.get("forward_from_chat")
    )
    fwd_chat_id = str((fwd_chat or {}).get("id") or "").strip() if isinstance(fwd_chat, dict) else ""
    from_own_channel = bool(fwd_chat_id and TELEGRAM_CHAT_ID and fwd_chat_id == TELEGRAM_CHAT_ID)

    has_promo = any(re.match(r"^Promo\s*:", ln, re.IGNORECASE) for ln in non_empty)
    has_origem = any(re.match(r"^Origem\s*:", ln, re.IGNORECASE) for ln in non_empty)
    has_audit_footer = any(
        ("Etapa 1:" in ln or "Auditoria:" in ln or "E1:" in ln or "Aud:" in ln or "Publicação original:" in ln)
        for ln in non_empty
    )
    if not (from_own_channel or (has_promo and has_origem and has_audit_footer)):
        return None

    produto = BOT_ALERT_PREFIX_RE.sub("", first).strip()
    if not produto:
        return None

    promo_eur = 0.0
    market_eur = 0.0
    min_hist = False
    condicoes = "Nenhuma"
    fontes = ""
    valor_compra = ""
    nota_qualidade = ""
    orig_stage1 = ""
    orig_audit = ""
    just_parts: list[str] = []

    for ln in non_empty[1:]:
        if re.match(r"^Promo\s*:", ln, re.IGNORECASE):
            m_p = re.search(r"Promo\s*:\s*([\d.,]+)\s*€", ln, re.IGNORECASE)
            m_m = re.search(r"Habitual\s*:\s*([\d.,]+)\s*€", ln, re.IGNORECASE)
            if m_p:
                promo_eur = round(to_float(m_p.group(1), 0.0), 2)
            if m_m:
                market_eur = round(to_float(m_m.group(1), 0.0), 2)
            if "mínimo histórico" in ln.lower() or "minimo historico" in ln.lower():
                min_hist = True
        elif re.match(r"^Origem\s*:", ln, re.IGNORECASE):
            m_c = re.search(r"Condi[çc][õo]es\s*:\s*(.+)$", ln, re.IGNORECASE)
            if m_c:
                condicoes = m_c.group(1).strip()
        elif re.match(r"^Refer[êe]ncias\s*:", ln, re.IGNORECASE):
            fontes = re.sub(r"^Refer[êe]ncias\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
        elif re.match(r"^Qualidade/pre[çc]o\s*:", ln, re.IGNORECASE):
            q_val = re.sub(r"^Qualidade/pre[çc]o\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
            if "—" in q_val:
                lvl, nota = q_val.split("—", 1)
                valor_compra = normalize_quality_rating(lvl.strip())
                nota_qualidade = nota.strip()
            else:
                valor_compra = normalize_quality_rating(q_val)
                if not valor_compra:
                    nota_qualidade = q_val
        elif re.match(r"^(?:Lojas\s+pesquisadas|Hist[óo]rico\s+canais|Mais\s+barato\s+na\s+Amazon\s+EU|Publica[çc][ãa]o\s+original)\s*:", ln, re.IGNORECASE):
            continue
        elif re.match(r"^Pesquisa\s*:", ln, re.IGNORECASE):
            m_s1 = re.search(r"(?:Etapa\s*1|E1)\s*:\s*([^|]+)", ln, re.IGNORECASE)
            m_au = re.search(r"(?:Auditoria|Aud)\s*:\s*(.+)$", ln, re.IGNORECASE)
            if m_s1:
                orig_stage1 = m_s1.group(1).strip()
            if m_au:
                orig_audit = re.sub(r"\s*#imperd[íi]vel\b", "", m_au.group(1), flags=re.IGNORECASE).strip()
        else:
            just_parts.append(ln)

    verdict = {
        "imperdivel": True,
        "super_deal": is_super_header,
        "confianca": "alta",
        "minimo_historico_real": min_hist,
        "produto": produto,
        "preco_promo_eur": promo_eur,
        "preco_mercado_habitual_eur": market_eur,
        "poupanca_eur": round(market_eur - promo_eur, 2) if (promo_eur > 0 and market_eur > promo_eur) else 0.0,
        "desconto_real_pct": round(((market_eur - promo_eur) / market_eur) * 100) if (promo_eur > 0 and market_eur > promo_eur) else 0,
        "condicoes": condicoes,
        "fontes": fontes,
        "valor_compra": valor_compra,
        "nota_qualidade": nota_qualidade,
        "justificacao": " ".join(just_parts).strip() or "Oferta já auditada e aprovada no canal.",
    }
    return {
        "verdict": verdict,
        "store_links": _extract_store_links_from_bot_msg(msg),
        "stage1_model": orig_stage1 or "validado no canal",
        "audit_status": f"Já validado no canal ({orig_audit})" if orig_audit else "Já validado no canal",
    }


def extract_forward_source(msg: dict) -> str:
    origin = msg.get("forward_origin")
    if isinstance(origin, dict):
        chat = origin.get("chat") or origin.get("sender_chat")
        if isinstance(chat, dict) and chat.get("title"):
            return f"Encaminhado ({chat['title']})"
        sender_user = origin.get("sender_user")
        if isinstance(sender_user, dict) and sender_user.get("first_name"):
            return f"Encaminhado ({sender_user['first_name']})"
        if origin.get("sender_user_name"):
            return f"Encaminhado ({origin['sender_user_name']})"
    fwd_chat = msg.get("forward_from_chat")
    if isinstance(fwd_chat, dict) and fwd_chat.get("title"):
        return f"Encaminhado ({fwd_chat['title']})"
    if msg.get("forward_sender_name"):
        return f"Encaminhado ({msg['forward_sender_name']})"
    return "Encaminhado (manual)"


def build_manual_fallback_query(final_url: str, asin: str | None) -> str:
    if asin:
        return f"{asin} amazon.es preço"
    if not _valid_http_url(final_url):
        return ""
    parsed = urlparse(final_url)
    segs = [unquote(s) for s in parsed.path.split("/") if s]
    words: list[str] = []
    for seg in segs:
        if seg.lower() in ("p", "dp", "gp", "product", "produtos", "produto", "pt", "es", "d"):
            continue
        cleaned = re.sub(r"[^A-Za-z0-9À-ÿ]+", " ", seg).strip()
        for w in cleaned.split():
            if len(w) >= 2:
                words.append(w)
    if not words:
        return ""
    return " ".join(words[:10])


def get_channels(cfg: dict) -> list[dict]:
    channels = cfg.get("channels")
    if isinstance(channels, list) and channels:
        return channels
    return [
        {
            "name": "Dezcontos.pt",
            "slug": "bilbiamtengarsada",
            "ignore_link_domains": ["dezcontos.pt"],
            "include_keywords": cfg.get("include_keywords", []),
            "exclude_keywords": cfg.get("exclude_keywords", []),
        }
    ]


def get_stage1_models(cfg: dict) -> list[str]:
    val = cfg.get("stage1_models")
    if isinstance(val, list):
        cleaned = [str(m).strip() for m in val if str(m).strip()]
        if cleaned:
            return list(dict.fromkeys(cleaned))
    single = str(cfg.get("model", "gemini-3.5-flash-lite")).strip()
    return [single or "gemini-3.5-flash-lite"]


def get_search_providers(cfg: dict) -> list[str]:
    valid = ("tinysearch", "tavily", "exa", "ddgs")
    raw = cfg.get("search_providers")
    if isinstance(raw, list):
        cleaned = [str(p).strip().lower() for p in raw if str(p).strip().lower() in valid]
        if cleaned:
            return list(dict.fromkeys(cleaned))
    legacy = str(cfg.get("search_order", "")).strip().lower()
    if legacy == "ddgs_first":
        return ["ddgs", "tinysearch", "tavily", "exa"]
    return ["tinysearch", "tavily", "exa", "ddgs"]


def get_manual_search_providers(cfg: dict) -> list[str]:
    valid = ("tinysearch", "tavily", "exa", "ddgs")
    raw = cfg.get("manual_search_providers")
    if isinstance(raw, list):
        cleaned = [str(p).strip().lower() for p in raw if str(p).strip().lower() in valid]
        if cleaned:
            return list(dict.fromkeys(cleaned))
    base = get_search_providers(cfg)
    if "tavily" in base:
        return ["tavily"] + [p for p in base if p != "tavily"]
    return base


def is_image_url(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    try:
        return urlparse(url).path.lower().endswith(IMAGE_URL_EXTS)
    except Exception:
        return False


def fetch_posts(http: httpx.Client, channel_cfg: dict) -> list[dict]:
    slug = channel_cfg["slug"].strip().lstrip("@")
    channel_url = f"https://t.me/s/{slug}"
    ignore_domains = [d.lower() for d in channel_cfg.get("ignore_link_domains", []) if d]

    def is_ignored_link(href: str) -> bool:
        if not _valid_http_url(href):
            return True
        low = href.lower()
        if "t.me/" in low:
            return True
        if is_image_url(href):
            return True
        if is_non_product_url_key(urlparse(href).path):
            return True
        return any(dom in low for dom in ignore_domains)

    resp = http.get(channel_url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    posts = []

    for msg in soup.select("div.tgme_widget_message"):
        post_id = msg.get("data-post")
        if not post_id:
            continue

        text_el = msg.select_one("div.tgme_widget_message_text")
        text = text_el.get_text("\n", strip=True) if text_el else ""
        if not text:
            continue

        links = [
            normalize_http_url(a["href"])
            for a in msg.select(
                "div.tgme_widget_message_text a[href], a.tgme_widget_message_inline_button[href]"
            )
            if _valid_http_url(a["href"])
        ]
        fallback_url = next(
            (
                u
                for u in links
                if not is_image_url(u)
                and "t.me/" not in u.lower()
                and not is_non_product_url_key(urlparse(u).path)
            ),
            "",
        )
        deal_url = next(
            (u for u in links if not is_ignored_link(u)),
            fallback_url,
        )

        image_url = None
        for sel in (
            "a.tgme_widget_message_photo_wrap",
            "i.tgme_widget_message_link_preview_photo",
            "i.link_preview_image",
            "i.link_preview_right_image",
            "i.tgme_widget_message_video_thumb",
        ):
            photo_el = msg.select_one(sel)
            if photo_el and "style" in photo_el.attrs:
                match = re.search(r"url\(['\"]?([^'\")]+)['\"]?\)", photo_el["style"])
                if match:
                    cand_img = html.unescape(match.group(1).strip())
                    if cand_img.startswith("//"):
                        cand_img = "https:" + cand_img
                    if _valid_http_url(cand_img):
                        image_url = cand_img
                        break
        if not image_url:
            image_url = next((u for u in links if is_image_url(u)), None)

        posts.append(
            {
                "id": post_id,
                "text": text,
                "url": deal_url,
                "image_url": image_url,
                "tg_url": f"https://t.me/{post_id}",
            }
        )

    return posts


def normalize_text(s: str) -> str:
    nfkd = unicodedata.normalize("NFKD", s)
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return stripped.lower().replace("\ufe0f", "").replace("\u200b", "")


def normalize_store_name(name: str) -> str:
    s = normalize_text(name)
    s = re.sub(r"\.(pt|es|com|eu|net|org)\b", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def passes_local_filter(
    text: str,
    channel_cfg: dict,
    dynamic_excludes: list[str] | None = None,
) -> bool:
    t = normalize_text(text)
    excludes = [kw for kw in channel_cfg.get("exclude_keywords", []) if kw]
    if isinstance(dynamic_excludes, list):
        excludes.extend(str(kw).strip() for kw in dynamic_excludes if str(kw).strip())
    if excludes and any(normalize_text(kw) in t for kw in excludes):
        return False
    includes = [kw for kw in channel_cfg.get("include_keywords", []) if kw]
    if includes and not any(normalize_text(kw) in t for kw in includes):
        return False
    return True


def is_excluded_url(url: str, channel_cfg: dict) -> bool:
    if not url:
        return False
    low = url.lower()
    patterns = [str(p).lower() for p in channel_cfg.get("exclude_url_patterns", []) if p]
    return any(pat in low for pat in patterns)


def is_amazon_own_brand(text: str) -> bool:
    return bool(AMAZON_OWN_BRAND_RE.search(normalize_text(text)))


def has_strong_signal(text: str, cfg: dict) -> bool:
    raw_kws = cfg.get("strong_signal_keywords")
    if isinstance(raw_kws, list) and raw_kws:
        keywords = [str(kw).strip() for kw in raw_kws if str(kw).strip()]
    else:
        keywords = list(DEFAULT_STRONG_SIGNAL_KEYWORDS)

    cleaned = NON_DEAL_SIGNAL_RE.sub(" ", normalize_text(text))
    for kw in keywords:
        norm_kw = normalize_text(kw).strip()
        if not norm_kw:
            continue
        if norm_kw[0].isalnum() and norm_kw[-1].isalnum():
            if re.search(rf"\b{re.escape(norm_kw)}\b", cleaned):
                return True
        elif norm_kw in cleaned:
            return True
    return False


SHORTENER_TRACKING_PARAMS = frozenset(
    {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref"}
)


def is_non_product_url_key(key: str) -> bool:
    s = str(key or "").strip()
    low = f"{s.lower().rstrip('/')}/"
    if any(seg in low for seg in NON_PRODUCT_URL_SEGMENTS):
        return True
    if s.lower().startswith("url:") and "?" not in s:
        rest = s[4:]
        host, _, path = rest.partition("/")
        host_low = host.lower()
        if any(dom in host_low for dom in SHORTENER_DOMAINS):
            leaf = path.strip("/").split("/")[-1] if path.strip("/") else ""
            if not leaf or (len(leaf) <= 4 and not any(ch.isdigit() for ch in leaf)):
                return True
    return False


def extract_asin(url: str) -> str | None:
    if not url:
        return None
    m = ASIN_RE.search(url)
    if not m:
        return None
    code = m.group(1).upper()
    low = url.lower()
    if "amazon." in low or "/amz/" in low or code.startswith("B0"):
        return code
    return None


def _is_shortener_url(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    host = urlparse(url).netloc.lower()
    return any(dom in host for dom in SHORTENER_DOMAINS)


def resolve_final_url(http: httpx.Client, url: str) -> tuple[str, str | None]:
    if not _valid_http_url(url):
        return "", None
    current_url = unwrap_affiliate_url(url)
    final_url = current_url

    for _hop in range(2):
        next_hop_url = ""
        try:
            with http.stream("GET", current_url, timeout=10) as resp:
                raw_chain = [str(r.url) for r in resp.history] + [str(resp.url)]
                chain: list[str] = []
                for u in raw_chain:
                    unwrapped = unwrap_affiliate_url(u)
                    if unwrapped not in chain:
                        chain.append(unwrapped)
                    norm_u = normalize_http_url(u)
                    if norm_u not in chain:
                        chain.append(norm_u)

                es_url = next((u for u in chain if "amazon.es/" in u.lower()), None)
                final_url = es_url or chain[-1]

                if not es_url and not extract_asin(final_url):
                    ct = resp.headers.get("content-type", "").lower()
                    if resp.status_code == 200 and "text/html" in ct:
                        chunks: list[str] = []
                        total = 0
                        for chunk in resp.iter_text():
                            chunks.append(chunk)
                            total += len(chunk)
                            if total >= 65536:
                                break
                        body = "".join(chunks).replace("\\/", "/")

                        meta_m = META_REFRESH_RE.search(body)
                        if meta_m:
                            cand = unwrap_affiliate_url(html.unescape(meta_m.group(1).strip()))
                            if _valid_http_url(cand) and cand != final_url:
                                final_url = cand
                                if not extract_asin(final_url):
                                    next_hop_url = final_url

                        if not next_hop_url and "amazon.es/" not in final_url.lower():
                            js_m = JS_REDIRECT_RE.search(body)
                            if js_m:
                                cand = unwrap_affiliate_url(html.unescape(js_m.group(1).strip()))
                                if _valid_http_url(cand) and cand != final_url:
                                    final_url = cand
                                    if not extract_asin(final_url):
                                        next_hop_url = final_url

                        if "amazon.es/" not in final_url.lower() and _is_shortener_url(final_url):
                            amz_m = AMAZON_ES_URL_RE.search(body)
                            if amz_m:
                                final_url = f"https://www.amazon.es/dp/{amz_m.group(1).upper()}"
                                next_hop_url = ""
                            elif not next_hop_url:
                                short_m = AMAZON_SHORT_URL_RE.search(body)
                                if short_m:
                                    cand = normalize_http_url(html.unescape(short_m.group(0).strip()))
                                    if _valid_http_url(cand) and cand != current_url:
                                        next_hop_url = cand
        except Exception as exc:
            log.warning("Falha ao resolver URL %s: %s", current_url, exc)
            break

        if not next_hop_url or next_hop_url == current_url:
            break
        current_url = next_hop_url

    final_url = unwrap_affiliate_url(final_url)
    asin = extract_asin(final_url) or extract_asin(url)
    if asin and "amazon.es" in final_url.lower():
        final_url = f"https://www.amazon.es/dp/{asin}"
    return final_url, asin


def make_cooldown_key(final_url: str, asin: str | None) -> str | None:
    if asin:
        return f"asin:{asin.upper()}"
    if not final_url:
        return None
    parsed = urlparse(final_url)
    if not parsed.netloc:
        return None
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    if not path:
        return None
    if is_non_product_url_key(path):
        return None
    if _is_shortener_url(final_url):
        qs_pairs = [
            f"{k}={v[0]}"
            for k, v in sorted(parse_qs(parsed.query).items())
            if k.lower() not in SHORTENER_TRACKING_PARAMS and v and str(v[0]).strip()
        ]
        if qs_pairs:
            return f"url:{host}{path}?{'&'.join(qs_pairs)}"
        leaf = path.strip("/").split("/")[-1]
        if len(leaf) <= 4 and not any(ch.isdigit() for ch in leaf):
            return None
    return f"url:{host}{path}"


def fetch_image_bytes(http: httpx.Client, image_url: str | None) -> bytes | None:
    if not image_url:
        return None
    clean_u = html.unescape(str(image_url).strip())
    if clean_u.startswith("//"):
        clean_u = "https:" + clean_u
    if not _valid_http_url(clean_u):
        return None
    for attempt in range(2):
        try:
            img_resp = http.get(clean_u, timeout=12)
            if img_resp.status_code == 200:
                if _is_valid_image_bytes(img_resp.content):
                    return img_resp.content
                log.warning("Imagem ignorada (conteúdo inválido/não-imagem): %s", clean_u[:120])
                return None
            if img_resp.status_code >= 500 and attempt == 0:
                time.sleep(0.8)
                continue
            return None
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.8)
                continue
            log.warning("Falha ao descarregar imagem (%s): %s", clean_u[:120], exc)
    return None


def parse_json_response(raw: str) -> dict | None:
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        log.warning("Resposta sem JSON válido: %s", raw[:200])
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        log.warning("JSON inválido devolvido pelo modelo.")
        return None


def extract_price_excerpt(text: str, max_len: int = 240) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    m = PRICE_RE.search(clean)
    if not m:
        return clean[:max_len]
    start = max(0, m.start() - 90)
    end = min(len(clean), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _collect_jsonld_prices(obj, found: list[str]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _collect_jsonld_prices(item, found)
    elif isinstance(obj, dict):
        obj_type = str(obj.get("@type", "")).lower()
        if "offer" in obj_type:
            currency = str(obj.get("priceCurrency", "")).upper()
            if not currency or currency == "EUR":
                for key in ("price", "lowPrice", "highPrice"):
                    val = obj.get(key)
                    if val is not None and str(val).strip():
                        num = to_float(val, -1.0)
                        if 0 < num < 50000:
                            found.append(f"{num:.2f} EUR")
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_jsonld_prices(v, found)


def is_price_page_fetchable(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if (
        not host
        or is_non_retailer_host(host)
        or any(dom in host for dom in SKIP_PRICE_DOMAINS)
        or host.endswith(SKIP_PRICE_TLDS)
        or path.endswith(SKIP_PRICE_EXTS)
    ):
        return False
    return True


def _extract_price_from_html_soup(soup) -> str | None:
    found: list[str] = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw_ld = script.string or script.get_text()
        if not raw_ld:
            continue
        try:
            _collect_jsonld_prices(json.loads(raw_ld), found)
        except Exception:
            continue

    if not found:
        curr_tag = soup.select_one(
            'meta[property="product:price:currency"], '
            'meta[property="og:price:currency"], '
            'meta[itemprop="priceCurrency"]'
        )
        currency = str(curr_tag.get("content", "")).upper() if curr_tag else ""
        if not currency or currency == "EUR":
            for sel in (
                'meta[property="product:price:amount"]',
                'meta[property="og:price:amount"]',
                'meta[itemprop="price"]',
            ):
                tag = soup.select_one(sel)
                if tag and tag.get("content"):
                    num = to_float(tag["content"], -1.0)
                    if 0 < num < 50000:
                        found.append(f"{num:.2f} EUR")

    if not found:
        return None
    unique = list(dict.fromkeys(found))[:3]
    return ", ".join(unique)


def fetch_page_price_and_meta(http: httpx.Client, url: str) -> tuple[str | None, str, bool]:
    """Extrai preço JSON-LD/meta, devolvendo (preço, url_canónico_resolvido, is_broken)."""
    clean_in = unwrap_direct_store_url(url) or normalize_http_url(url)
    if not is_price_page_fetchable(clean_in):
        return None, clean_in, False

    try:
        resp = http.get(clean_in, timeout=4.0)
        if resp.status_code in (404, 410):
            return None, clean_in, True
        if resp.status_code != 200:
            return None, clean_in, False
        final_u = unwrap_direct_store_url(str(resp.url)) or clean_in
        if not is_amazon_history_domain(final_u):
            final_host = urlparse(final_u).netloc.lower()
            if not final_host or is_non_retailer_host(final_host):
                return None, final_u, True
            is_cat_f, pdp_f = _url_product_page_signals(final_u)
            if is_cat_f or pdp_f <= 0:
                return None, final_u, True
        if "text/html" not in resp.headers.get("content-type", "").lower():
            return None, final_u, False
        soup = BeautifulSoup(resp.text[:300000], "html.parser")
        title_tag = soup.find("title")
        title_txt = title_tag.get_text(" ", strip=True) if title_tag else ""
        if title_txt and SOFT_404_TITLE_RE.search(title_txt):
            return None, final_u, True
        return _extract_price_from_html_soup(soup), final_u, False
    except Exception:
        return None, clean_in, False


def extract_page_price(http: httpx.Client, url: str) -> str | None:
    price, _final_u, is_broken = fetch_page_price_and_meta(http, url)
    return None if is_broken else price


def is_tinyfetch_price_fetchable(url: str, allow_amazon: bool = False) -> bool:
    if not _valid_http_url(url) or is_search_engine_url(url):
        return False
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if (
        not host
        or is_non_retailer_host(host)
        or any(dom in host for dom in TINYFETCH_SKIP_DOMAINS)
        or host.endswith(SKIP_PRICE_TLDS)
        or path.endswith(SKIP_PRICE_EXTS)
    ):
        return False
    if not allow_amazon and ("amazon." in host or "amzn." in host):
        return False
    return True


def extract_prices_from_markdown(md_text: str) -> str | None:
    if not md_text:
        return None
    snippet = md_text[:6000]
    found: list[str] = []
    for raw_line in snippet.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if MD_PRICE_STOP_SECTION_RE.search(line):
            break
        cleaned = MD_STRIKE_PRICE_RE.sub(" ", line)
        if MD_PRICE_NOISE_LINE_RE.search(cleaned):
            continue
        for m in PRICE_RE.findall(cleaned):
            num = to_float(m, -1.0)
            if 0.5 <= num < 50000:
                val_s = f"{num:.2f} EUR"
                if val_s not in found:
                    found.append(val_s)
                    if len(found) >= 3:
                        return ", ".join(found)
    return ", ".join(found) if found else None


def fetch_tinyfetch_prices(
    http: httpx.Client,
    urls: list[str],
    provider_state: dict | None,
    state: dict | None,
    cfg: dict | None,
    search_meta: dict | None = None,
) -> dict[str, str]:
    if not TINYSEARCH_API_KEY or not urls:
        return {}
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if not cfg_d.get("tinyfetch_enabled", True):
        return {}

    p_map = provider_state if isinstance(provider_state, dict) else {}
    tf_state = p_map.setdefault("tinyfetch", {"disabled": False})
    if tf_state.get("disabled"):
        return {}

    cap = get_search_provider_cap("tinyfetch", cfg_d)
    today_cnt, _month_cnt = get_search_usage_counts(state, "tinyfetch")
    if cap > 0 and today_cnt >= cap:
        log.info("TinyFetch no teto diário (%d/%d) — a saltar.", today_cnt, cap)
        tf_state["disabled"] = True
        return {}

    dedup_urls: list[str] = []
    for u in urls:
        nu = unwrap_direct_store_url(u) or normalize_http_url(u)
        if _valid_http_url(nu) and nu not in dedup_urls:
            dedup_urls.append(nu)
    if not dedup_urls:
        return {}

    max_batch = 4
    if cap > 0:
        max_batch = min(max_batch, max(0, cap - today_cnt))
    if max_batch <= 0:
        tf_state["disabled"] = True
        return {}
    batch_urls = dedup_urls[:max_batch]

    try:
        resp = http.post(
            "https://api.fetch.tinyfish.ai",
            headers={
                "X-API-Key": TINYSEARCH_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "urls": batch_urls,
                "format": "markdown",
                "ttl": 0,
            },
            timeout=20,
        )
        if resp.status_code in (401, 402, 403, 404):
            log.warning(
                "TinyFetch indisponível/sem saldo (%d) — desativado nesta execução.",
                resp.status_code,
            )
            record_search_provider_error(state, "tinyfetch", f"erro {resp.status_code}", blocked=True)
            tf_state["disabled"] = True
            return {}
        if resp.status_code == 429:
            body_low = resp.text.lower()
            is_daily = any(
                tok in body_low
                for tok in (
                    "free_allowance_exhausted",
                    "daily_limit_exceeded",
                    "insufficient_credits",
                )
            )
            log.warning(
                "TinyFetch atingiu limite 429 (%s).",
                "quota diária" if is_daily else "limite por minuto",
            )
            record_search_provider_error(state, "tinyfetch", "quota 429" if is_daily else "limite 429", blocked=is_daily)
            if is_daily:
                tf_state["disabled"] = True
            return {}
        if resp.status_code in (500, 502, 503, 504):
            log.warning("TinyFetch temporariamente indisponível (%d).", resp.status_code)
            record_search_provider_error(state, "tinyfetch", f"erro {resp.status_code}")
            return {}

        resp.raise_for_status()
        data = resp.json()
        raw_results = data.get("results") or []
        prices_by_url: dict[str, str] = {}
        succeeded_urls = 0

        for idx, item in enumerate(raw_results):
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or (batch_urls[idx] if idx < len(batch_urls) else "")).strip()
            md_text = str(item.get("text") or item.get("markdown") or item.get("content") or "").strip()
            if not md_text:
                continue
            succeeded_urls += 1
            extracted = extract_prices_from_markdown(md_text)
            if extracted and item_url:
                prices_by_url[item_url] = extracted
                canon = unwrap_direct_store_url(item_url)
                if canon:
                    prices_by_url[canon] = extracted

        clear_search_provider_error(state, "tinyfetch")
        if succeeded_urls > 0:
            t_cnt, m_cnt = increment_search_usage(state, "tinyfetch", count=succeeded_urls)
            badge = format_provider_usage_badge("tinyfetch", t_cnt, m_cnt, cap)
            if isinstance(search_meta, dict) and prices_by_url:
                if "tinyfetch" not in search_meta.setdefault("sources", []):
                    search_meta["sources"].append("tinyfetch")
                if badge:
                    search_meta.setdefault("source_usage", {})["tinyfetch"] = badge
            log.info(
                "TinyFetch: %d/%d URL(s) lidos -> %d preço(s) extraído(s)%s",
                succeeded_urls,
                len(batch_urls),
                len({v for v in prices_by_url.values()}),
                f" [{badge}]" if badge else "",
            )
        return prices_by_url
    except Exception as exc:
        log.warning("Erro temporário na TinyFetch (%s).", exc)
        return {}


PT_VAT_RATE = 1.23
AMAZON_EU_MARKETS: tuple[dict, ...] = (
    {"code": "de", "label": "Amazon.de", "domain": "www.amazon.de", "vat": 1.19},
    {"code": "fr", "label": "Amazon.fr", "domain": "www.amazon.fr", "vat": 1.20},
    {"code": "it", "label": "Amazon.it", "domain": "www.amazon.it", "vat": 1.22},
    {"code": "es", "label": "Amazon.es", "domain": "www.amazon.es", "vat": 1.21, "shipping_pt": 0.0},
)
AMAZON_EU_CAPTCHA_RE = re.compile(
    r"(?:captcha|enter\s+the\s+characters\s+you\s+see|type\s+the\s+characters|"
    r"make\s+sure\s+you(?:'|’)?re\s+not\s+a\s+robot|robot\s+check|"
    r"geben\s+sie\s+die\s+zeichen\s+ein|saisissez\s+les\s+caract[èe]res|"
    r"inserisci\s+i\s+caratteri|dogsofamazon|sorry!\s+we\s+couldn(?:'|’)?t\s+find\s+that\s+page|"
    r"seite\s+wurde\s+nicht\s+gefunden|page\s+introuvable|pagina\s+non\s+trovata)",
    re.IGNORECASE,
)
AMAZON_EU_UNAVAILABLE_RE = re.compile(
    r"(?:currently\s+unavailable|temporarily\s+out\s+of\s+stock|"
    r"derzeit\s+nicht\s+verf[üu]gbar|vor[üu]bergehend\s+nicht\s+auf\s+lager|"
    r"actuellement\s+indisponible|temporairement\s+en\s+rupture|"
    r"attualmente\s+non\s+disponibile|temporaneamente\s+non\s+disponibile|"
    r"no\s+disponible\s+por\s+el\s+momento|temporalmente\s+sin\s+stock)",
    re.IGNORECASE,
)
AMAZON_EU_ADD_TO_CART_RE = re.compile(
    r"(?:in\s+den\s+einkaufswagen|jetzt\s+kaufen|"
    r"ajouter\s+au\s+panier|acheter\s+cet\s+article|"
    r"aggiungi\s+al\s+carrello|acquista\s+ora|"
    r"a[ñn]adir\s+a\s+la\s+cesta|comprar\s+ya|"
    r"add\s+to\s+basket|add\s+to\s+cart|buy\s+now)",
    re.IGNORECASE,
)
AMAZON_EU_FBA_RE = re.compile(
    r"(?:"
    r"versand(?:\s+und\s+verkauf)?\s*(?:durch|:)\s*[\*\[\]\s]{0,6}amazon|"
    r"verkauf\s+und\s+versand\s+durch\s+[\*\[\]\s]{0,6}amazon|"
    r"versender\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"verk[äa]ufer\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"exp[ée]di[ée]\s+par\s+[\*\[\]\s]{0,6}amazon|"
    r"vendu\s+et\s+exp[ée]di[ée]\s+par\s+[\*\[\]\s]{0,6}amazon|"
    r"exp[ée]diteur\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"vendeur\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"spedito\s+da\s+[\*\[\]\s]{0,6}amazon|"
    r"venduto\s+e\s+spedito\s+da\s+[\*\[\]\s]{0,6}amazon|"
    r"spedizione\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"venditore\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"enviado\s+por\s+[\*\[\]\s]{0,6}amazon|"
    r"vendido\s+y\s+enviado\s+por\s+[\*\[\]\s]{0,6}amazon|"
    r"ships\s+from\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon|"
    r"dispatched\s+from\s+(?:and\s+sold\s+by\s+)?[\*\[\]\s]{0,6}amazon|"
    r"fulfilled\s+by\s+[\*\[\]\s]{0,6}amazon|"
    r"sold\s+by\s*[:|\s]{1,4}[\*\[\]\s]{0,6}amazon"
    r")",
    re.IGNORECASE,
)
AMAZON_EU_STOP_RE = re.compile(
    r"(?:[äa]hnliche\s+produkte|kunden,\s+die\s+diesen\s+artikel|gesponserte\s+produkte|"
    r"wird\s+oft\s+zusammen\s+gekauft|weitere\s+artikel\s+entdecken|"
    r"produits\s+similaires|produits\s+sponsoris[ée]s|fr[ée]quemment\s+achet[ée]s\s+ensemble|"
    r"les\s+clients\s+ayant\s+consult[ée]|autres\s+vendeurs|"
    r"prodotti\s+simili|prodotti\s+sponsorizzati|spesso\s+comprati\s+insieme|"
    r"i\s+clienti\s+che\s+hanno\s+visto|altri\s+venditori|"
    r"productos\s+relacionados|productos\s+patrocinados|comprados\s+juntos\s+habitualmente|"
    r"sponsored\s+products|frequently\s+bought\s+together|customers\s+who\s+viewed)",
    re.IGNORECASE,
)
AMAZON_EU_NOISE_LINE_RE = re.compile(
    r"(?:\buvp\b|\bstatt\b|bisheriger\s+preis|unverbindliche\s+preisempfehlung|mittlerer\s+preis|"
    r"sparen\s+sie|pro\s+monat|monatlich|monatsraten|versandkosten|gratis\s+versand|kostenlose\s+lieferung|"
    r"gebraucht|retourenkauf|secondhand|general[üu]berholt|versicherung|schutzplan|geschenkkarte|gutschein|"
    r"prix\s+conseill[ée]|ancien\s+prix|prix\s+m[ée]dian|prix\s+le\s+plus\s+bas|[ée]conomisez|"
    r"par\s+mois|mensualit[ée]s|en\s+\d+x|frais\s+de\s+livraison|livraison\s+gratuite|"
    r"d['’]occasion|\boccasion\b|reconditionn[ée]|seconde\s+main|assurance|carte\s+cadeau|"
    r"prezzo\s+consigliato|prezzo\s+mediano|prezzo\s+pi[ùu]\s+basso|prezzo\s+precedente|risparmi|"
    r"al\s+mese|\brate\b|spese\s+di\s+spedizione|spedizione\s+gratuita|"
    r"\busato\b|ricondizionato|seconda\s+mano|protezione|buono\s+regalo|"
    r"precio\s+recomendado|precio\s+mediano|precio\s+anterior|ahorras|al\s+mes|cuotas|"
    r"segunda\s+mano|reacondicionado|refurbished|renewed|\bused\b|warehouse|protect\+)",
    re.IGNORECASE,
)
AMAZON_EU_UNIT_PRICE_RE = re.compile(
    r"(?:\(\s*(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*)\s*/[^)]{1,24}\))|"
    r"(?:(?:\d[\d.,]*\s*€|€\s*\d[\d.,]*)\s*/\s*[a-zA-ZÀ-ÿ]+)",
    re.IGNORECASE,
)
AMAZON_EU_SPLIT_PRICE_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[.,]\d{3})*)[.,]\s*\n\s*(\d{2})\s*€"
)
AMAZON_EU_SPLIT_PRICE_PRE_RE = re.compile(
    r"€\s*(\d{1,3}(?:[.,]\d{3})*)[.,]\s*\n\s*(\d{2})(?!\d)"
)
AMAZON_EU_MULTI_UNIT_RE = re.compile(
    r"(?:\b[2-9]\s*x\b|\b(?:leve|lleva|compra(?:r)?|na\s+compra\s+de)\s+[2-9]\b|"
    r"\b2\.?[ªa]\s+unidade?\b|\bcompra\s+m[úu]ltipla\b|\bpack\s+obrigat[óo]rio\b)",
    re.IGNORECASE,
)
AMAZON_EU_RESCUE_DISQUALIFY_RE = re.compile(
    r"\b(?:marca\s+(?:gen[ée]rica|pr[óo]pria|desconhecida)|dropshipping|"
    r"modelo\s+diferente|vers[ãa]o\s+(?:diferente|superior|inferior)|produto\s+diferente|"
    r"pvpr\s+inflacionad|cup[ãa]o\s+falso|recondicionad|segunda\s+m[ãa]o|esgotad[oa])\b",
    re.IGNORECASE,
)


def _parse_amazon_eu_offer_markdown(
    md_text: str,
    ref_price_eur: float,
    require_fba: bool = True,
) -> tuple[float | None, str]:
    """Extrai o preço Buy Box em EUR de uma página Amazon EU em markdown (devolve (preço, motivo))."""
    if not md_text or len(md_text.strip()) < 80:
        return None, "vazio"

    head = md_text[:12000]
    if AMAZON_EU_CAPTCHA_RE.search(head[:4000]):
        return None, "captcha"

    # Truncate at related/sponsored carousels to stay inside main product Buy Box
    stop_m = AMAZON_EU_STOP_RE.search(head)
    main_section = head[: stop_m.start()] if stop_m and stop_m.start() > 250 else head[:7000]

    if AMAZON_EU_UNAVAILABLE_RE.search(main_section[:4500]) and not AMAZON_EU_ADD_TO_CART_RE.search(main_section):
        return None, "indisponivel"

    if require_fba and not AMAZON_EU_FBA_RE.search(head[:9000]):
        return None, "nao_fba"

    # Rejoin split whole+fraction Amazon prices (e.g. "129,\n99 €" -> "129,99 €")
    normalized_md = AMAZON_EU_SPLIT_PRICE_RE.sub(r"\1,\2 €", main_section)
    normalized_md = AMAZON_EU_SPLIT_PRICE_PRE_RE.sub(r"€\1,\2", normalized_md)

    min_plausible = max(10.0, ref_price_eur * 0.40) if ref_price_eur > 0 else 10.0
    max_plausible = ref_price_eur * 1.80 if ref_price_eur > 0 else 50000.0

    for raw_line in normalized_md.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if MD_PRICE_STOP_SECTION_RE.search(line) or AMAZON_EU_STOP_RE.search(line):
            break
        cleaned = MD_STRIKE_PRICE_RE.sub(" ", line)
        cleaned = AMAZON_EU_UNIT_PRICE_RE.sub(" ", cleaned)
        if MD_PRICE_NOISE_LINE_RE.search(cleaned) or AMAZON_EU_NOISE_LINE_RE.search(cleaned):
            continue
        for m in PRICE_RE.findall(cleaned):
            num = round(to_float(m, -1.0), 2)
            if min_plausible <= num <= max_plausible:
                return num, "ok"

    return None, "sem_preco"


def _detect_amazon_market_code(url: str) -> str:
    if not _valid_http_url(url):
        return ""
    host = urlparse(url).netloc.lower()
    for m in AMAZON_EU_MARKETS:
        if host.endswith(f"amazon.{m['code']}"):
            return m["code"]
    return ""


def check_amazon_eu_cheaper(
    http: httpx.Client,
    asin: str | None,
    current_promo_eur: float,
    final_url: str,
    product_label: str,
    condicoes: str,
    provider_state: dict | None,
    state: dict | None,
    cfg: dict | None,
    search_meta: dict | None = None,
    market_eur: float = 0.0,
) -> dict | None:
    """Verifica amazon.de/.fr/.it via TinyFetch em lote; devolve a melhor oferta SE compensar em PT (IVA 23% + portes)."""
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if not cfg_d.get("amazon_eu_compare_enabled", True):
        return None
    if not TINYSEARCH_API_KEY or not cfg_d.get("tinyfetch_enabled", True):
        return None
    asin_clean = str(asin or "").strip().upper()
    if not asin_clean or not re.match(r"^[A-Z0-9]{10}$", asin_clean):
        return None

    min_price = to_float(cfg_d.get("amazon_eu_min_price_eur", 40.0), 40.0)
    if current_promo_eur < min_price:
        return None

    if AMAZON_EU_MULTI_UNIT_RE.search(f"{product_label} {condicoes}"):
        return None

    p_map = provider_state if isinstance(provider_state, dict) else {}
    tf_state = p_map.setdefault("tinyfetch", {"disabled": False})
    if tf_state.get("disabled"):
        return None

    cap = get_search_provider_cap("tinyfetch", cfg_d)
    today_cnt, _month_cnt = get_search_usage_counts(state, "tinyfetch")
    if cap > 0 and today_cnt >= cap:
        tf_state["disabled"] = True
        return None

    src_code = _detect_amazon_market_code(final_url) or "es"
    target_markets = [m for m in AMAZON_EU_MARKETS if m["code"] != src_code][:3]
    if cap > 0:
        remaining = max(0, cap - today_cnt)
        if remaining == 0:
            tf_state["disabled"] = True
            return None
        target_markets = target_markets[:remaining]
    if not target_markets:
        return None

    url_to_market: dict[str, dict] = {}
    batch_urls: list[str] = []
    for m in target_markets:
        u = f"https://{m['domain']}/dp/{asin_clean}"
        batch_urls.append(u)
        url_to_market[u] = m

    shipping_default = max(0.0, to_float(cfg_d.get("amazon_eu_shipping_eur", 9.50), 9.50))
    min_sav_eur = max(0.0, to_float(cfg_d.get("amazon_eu_min_savings_eur", 5.0), 5.0))
    min_sav_pct = max(0.0, to_float(cfg_d.get("amazon_eu_min_savings_pct", 5.0), 5.0))
    require_fba = bool(cfg_d.get("amazon_eu_require_fulfilled_by_amazon", True))
    ref_p = max(current_promo_eur, market_eur) if market_eur > 0 else current_promo_eur

    try:
        resp = http.post(
            "https://api.fetch.tinyfish.ai",
            headers={
                "X-API-Key": TINYSEARCH_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "urls": batch_urls,
                "format": "markdown",
                "ttl": 0,
            },
            timeout=22,
        )
        if resp.status_code in (401, 402, 403, 404):
            log.warning("TinyFetch (Amazon EU) indisponível (%d) — desativado nesta execução.", resp.status_code)
            record_search_provider_error(state, "tinyfetch", f"erro {resp.status_code}", blocked=True)
            tf_state["disabled"] = True
            return None
        if resp.status_code == 429:
            body_low = resp.text.lower()
            is_daily = any(tok in body_low for tok in ("free_allowance_exhausted", "daily_limit_exceeded", "insufficient_credits"))
            record_search_provider_error(state, "tinyfetch", "quota 429" if is_daily else "limite 429", blocked=is_daily)
            if is_daily:
                tf_state["disabled"] = True
            return None
        if resp.status_code >= 500:
            record_search_provider_error(state, "tinyfetch", f"erro {resp.status_code}")
            return None

        resp.raise_for_status()
        data = resp.json()
        raw_results = data.get("results") or []
        clear_search_provider_error(state, "tinyfetch")

        succeeded_urls = 0
        stats = {"ok": 0, "captcha": 0, "indisponivel": 0, "nao_fba": 0, "sem_preco": 0}
        candidates: list[dict] = []

        for idx, item in enumerate(raw_results):
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or (batch_urls[idx] if idx < len(batch_urls) else "")).strip()
            md_text = str(item.get("text") or item.get("markdown") or item.get("content") or "").strip()
            if not md_text:
                continue
            succeeded_urls += 1

            market = url_to_market.get(item_url)
            if market is None:
                m_code = _detect_amazon_market_code(item_url)
                market = next((m for m in target_markets if m["code"] == m_code), None)
            if market is None:
                continue

            local_price, reason = _parse_amazon_eu_offer_markdown(
                md_text,
                ref_price_eur=ref_p,
                require_fba=require_fba,
            )
            stats[reason] = stats.get(reason, 0) + 1
            if local_price is None:
                continue

            pt_vat_price = round(local_price * (PT_VAT_RATE / float(market["vat"])), 2)
            ship = float(market["shipping_pt"]) if "shipping_pt" in market else shipping_default
            est_total = round(pt_vat_price + ship, 2)
            sav_eur = round(current_promo_eur - est_total, 2)
            sav_pct = round((sav_eur / current_promo_eur) * 100, 1) if current_promo_eur > 0 else 0.0

            candidates.append(
                {
                    "code": market["code"],
                    "store": market["label"],
                    "url": f"https://{market['domain']}/dp/{asin_clean}",
                    "local_price_eur": local_price,
                    "pt_vat_price_eur": pt_vat_price,
                    "shipping_eur": round(ship, 2),
                    "est_total_eur": est_total,
                    "savings_vs_es_eur": sav_eur,
                    "savings_vs_es_pct": round(sav_pct),
                    "orig_promo_eur": round(current_promo_eur, 2),
                    "orig_store": f"Amazon.{src_code}",
                }
            )

        badge = ""
        if succeeded_urls > 0:
            t_cnt, m_cnt = increment_search_usage(state, "tinyfetch", count=succeeded_urls)
            badge = format_provider_usage_badge("tinyfetch", t_cnt, m_cnt, cap)
            increment_daily_metric(state, "amz_eu_checked", cfg=cfg_d)

        better = [
            c
            for c in candidates
            if c["savings_vs_es_eur"] >= min_sav_eur
            and (c["savings_vs_es_eur"] / current_promo_eur) * 100.0 >= min_sav_pct
        ]
        better.sort(key=lambda c: c["est_total_eur"])
        best = better[0] if better else None
        if best:
            increment_daily_metric(state, "amz_eu_cheaper", cfg=cfg_d)

        if best and isinstance(search_meta, dict):
            if "tinyfetch" not in search_meta.setdefault("sources", []):
                search_meta["sources"].append("tinyfetch")
            if badge:
                search_meta.setdefault("source_usage", {})["tinyfetch"] = badge

        if best:
            log.info(
                "Amazon EU [%s]: %d/%d lidas (ok=%d, captcha=%d, indisp=%d, nao_fba=%d) -> melhor %s %.2f € (~%.2f € PT) vs %.2f € (-%.2f €)%s",
                asin_clean,
                succeeded_urls,
                len(batch_urls),
                stats["ok"],
                stats["captcha"],
                stats["indisponivel"],
                stats["nao_fba"],
                best["store"],
                best["local_price_eur"],
                best["est_total_eur"],
                current_promo_eur,
                best["savings_vs_es_eur"],
                f" [{badge}]" if badge else "",
            )
        else:
            log.info(
                "Amazon EU [%s]: %d/%d lidas (ok=%d, captcha=%d, indisp=%d, nao_fba=%d) -> nenhuma mais barata que %.2f €%s",
                asin_clean,
                succeeded_urls,
                len(batch_urls),
                stats["ok"],
                stats["captcha"],
                stats["indisponivel"],
                stats["nao_fba"],
                current_promo_eur,
                f" [{badge}]" if badge else "",
            )
        return best
    except Exception as exc:
        log.warning("Erro temporário na comparação Amazon EU [%s] (%s).", asin_clean, exc)
        return None


def _extract_verified_external_market_prices(
    verdict: dict,
    is_amazon_deal: bool,
    evidence_has_amazon_history: bool,
) -> dict[str, float]:
    raw_prices = verdict.get("precos_mercado_encontrados")
    by_store: dict[str, float] = {}
    if not isinstance(raw_prices, list):
        return by_store
    for item in raw_prices:
        if not isinstance(item, dict):
            continue
        store = normalize_store_name(str(item.get("loja", "")))
        price = to_float(item.get("preco_eur"), -1.0)
        if is_invalid_market_store_name(store):
            continue
        if is_amazon_deal:
            if is_plain_amazon_store_name(store):
                continue
            if is_amazon_history_store_name(store) and not evidence_has_amazon_history:
                continue
        if 0 < price < 50000:
            by_store[store] = min(by_store.get(store, price), price)
    return by_store


def try_rescue_with_amazon_eu(
    http: httpx.Client,
    verdict: dict,
    asin: str | None,
    final_url: str,
    cfg: dict,
    provider_state: dict | None,
    state: dict | None,
    search_meta: dict | None,
    strong_signal: bool = False,
    is_amazon_deal: bool = True,
    evidence_has_amazon_history: bool = False,
) -> tuple[bool, dict | None, bool]:
    """Modo 2: tenta resgatar oferta Amazon rejeitada na Etapa 1 se outra Amazon EU atingir o desconto mínimo.
    Devolve (rescued, best_eu_offer_if_any, tinyfetch_was_checked)."""
    if not cfg.get("amazon_eu_compare_enabled", True) or not cfg.get("amazon_eu_rescue_enabled", True):
        return False, None, False
    if not is_amazon_deal or not asin:
        return False, None, False
    if str(verdict.get("confianca", "")).strip().lower() != "alta":
        return False, None, False

    just_text = str(verdict.get("justificacao") or "").strip()
    if just_text and AMAZON_EU_RESCUE_DISQUALIFY_RE.search(just_text):
        return False, None, False

    s1_promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    min_price = to_float(cfg.get("amazon_eu_min_price_eur", 40.0), 40.0)
    if s1_promo < min_price:
        return False, None, False

    min_sources = (
        int(cfg.get("strong_signal_min_market_sources", 1))
        if strong_signal
        else int(cfg.get("min_market_sources", 2))
    )
    by_store = _extract_verified_external_market_prices(
        verdict,
        is_amazon_deal=is_amazon_deal,
        evidence_has_amazon_history=evidence_has_amazon_history,
    )
    if len(by_store) < min_sources:
        return False, None, False

    median_market = round(statistics.median(by_store.values()), 2)
    if cfg.get("media_90d_cap_enabled", True):
        m90_res = _extract_valid_media_90d(verdict.get("media_90d_eur"), s1_promo)
        if m90_res > 0 and m90_res < median_market:
            median_market = m90_res
    if median_market < min_price:
        return False, None, False

    eu_offer = check_amazon_eu_cheaper(
        http=http,
        asin=asin,
        current_promo_eur=s1_promo,
        final_url=final_url,
        product_label=str(verdict.get("produto") or ""),
        condicoes=str(verdict.get("condicoes") or ""),
        provider_state=provider_state,
        state=state,
        cfg=cfg,
        search_meta=search_meta,
        market_eur=median_market,
    )
    if not eu_offer:
        return False, None, True

    probe = dict(verdict)
    probe["imperdivel"] = True
    probe["confianca"] = "alta"
    probe["preco_promo_eur"] = eu_offer["est_total_eur"]
    probe["preco_mercado_habitual_eur"] = median_market
    if not should_notify(probe, cfg):
        return False, eu_offer, True

    verdict["imperdivel"] = True
    verdict["confianca"] = "alta"
    verdict["preco_promo_eur"] = eu_offer["est_total_eur"]
    verdict["preco_mercado_habitual_eur"] = median_market
    verdict["poupanca_eur"] = probe["poupanca_eur"]
    verdict["desconto_real_pct"] = probe["desconto_real_pct"]
    verdict["mediana_fontes"] = [f"{k}: {v:.2f} EUR" for k, v in by_store.items()]
    verdict["amazon_eu_rescued"] = True
    verdict["amazon_eu_offer"] = eu_offer

    eu_cond = (
        f"Compra na {eu_offer['store']} ({eu_offer['local_price_eur']:.2f} € + ajuste IVA 23%"
        + (f" + ~{eu_offer['shipping_eur']:.2f} € portes)" if eu_offer["shipping_eur"] > 0 else ")")
    )
    prev_cond = str(verdict.get("condicoes") or "").strip()
    if prev_cond and normalize_text(prev_cond) != "nenhuma":
        verdict["condicoes"] = f"{eu_cond}; {prev_cond}"
    else:
        verdict["condicoes"] = eu_cond

    verdict["justificacao"] = (
        f"Resgatado via {eu_offer['store']}: {eu_offer['local_price_eur']:.2f} € "
        f"(~{eu_offer['est_total_eur']:.2f} € em PT c/ IVA 23% e portes) vs {s1_promo:.2f} € na {eu_offer['orig_store']} "
        f"e mediana externa de {median_market:.2f} € (-{probe['desconto_real_pct']}%)."
    )
    increment_daily_metric(state, "amz_eu_rescued", cfg=cfg)
    return True, eu_offer, True


def search_tinysearch(
    http: httpx.Client,
    query: str,
    location: str = "PT",
    language: str = "pt",
    purpose: str = "",
    state: dict | None = None,
    exclude_domains: str | list[str] | tuple[str, ...] | None = None,
) -> tuple[list[dict], bool, bool]:
    if not TINYSEARCH_API_KEY:
        return [], True, False
    headers = {"X-API-Key": TINYSEARCH_API_KEY}
    params: dict[str, str] = {
        "query": query[:2000],
        "domain_type": "web",
    }
    if location:
        params["location"] = location
    if language:
        params["language"] = language
    if purpose:
        params["purpose"] = purpose[:2000]
    if exclude_domains:
        if isinstance(exclude_domains, str):
            excl_str = exclude_domains.strip()
        else:
            excl_str = ",".join(dict.fromkeys(str(d).strip() for d in exclude_domains if str(d).strip()))
        if excl_str:
            params["exclude_domains"] = excl_str

    try:
        resp = http.get("https://api.search.tinyfish.ai/", headers=headers, params=params, timeout=15)
        if resp.status_code == 400 and "exclude_domains" in params:
            log.warning(
                "TinySearch devolveu 400 com exclude_domains (%s) — a repetir sem exclude_domains.",
                resp.text[:160],
            )
            params_no_excl = {k: v for k, v in params.items() if k != "exclude_domains"}
            resp = http.get(
                "https://api.search.tinyfish.ai/",
                headers=headers,
                params=params_no_excl,
                timeout=15,
            )
        if resp.status_code == 400 and len(params) > 1:
            log.warning(
                "TinySearch devolveu 400 (%s) — a repetir apenas com query.",
                resp.text[:160],
            )
            resp = http.get(
                "https://api.search.tinyfish.ai/",
                headers=headers,
                params={"query": query[:2000]},
                timeout=15,
            )
        if resp.status_code in (401, 402, 403, 404):
            log.warning(
                "TinySearch indisponível/sem saldo (%d) — a avançar na cadeia de pesquisa.",
                resp.status_code,
            )
            record_search_provider_error(state, "tinysearch", f"erro {resp.status_code}", blocked=True)
            return [], True, True
        if resp.status_code == 429:
            body_low = resp.text.lower()
            is_daily = any(
                tok in body_low
                for tok in (
                    "free_allowance_exhausted",
                    "daily_limit_exceeded",
                    "insufficient_credits",
                )
            )
            log.warning(
                "TinySearch atingiu limite 429 (%s) — a avançar na cadeia de pesquisa.",
                "quota diária" if is_daily else "limite por minuto",
            )
            record_search_provider_error(state, "tinysearch", "quota 429" if is_daily else "limite 429", blocked=is_daily)
            return [], is_daily, True
        if resp.status_code in (500, 502, 503, 504):
            log.warning(
                "TinySearch temporariamente indisponível (%d) — a avançar na cadeia de pesquisa.",
                resp.status_code,
            )
            record_search_provider_error(state, "tinysearch", f"erro {resp.status_code}")
            return [], False, True
        resp.raise_for_status()
        data = resp.json()
        results = [
            {
                "title": r.get("title") or "",
                "href": r.get("url") or "",
                "body": r.get("snippet") or "",
            }
            for r in (data.get("results") or [])
            if isinstance(r, dict)
        ]
        clear_search_provider_error(state, "tinysearch")
        return results, False, False
    except Exception as exc:
        log.warning("Erro temporário na TinySearch (%s) — a avançar na cadeia de pesquisa.", exc)
        return [], False, True


def search_tavily(
    http: httpx.Client,
    query: str,
    state: dict | None = None,
) -> tuple[list[dict], bool, bool]:
    if not TAVILY_API_KEY:
        return [], True, False
    try:
        resp = http.post(
            "https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {TAVILY_API_KEY}"},
            json={
                "query": query,
                "search_depth": "basic",
                "max_results": 6,
                "include_answer": False,
            },
            timeout=15,
        )
        if resp.status_code in (401, 402, 403, 429, 432, 433):
            log.warning(
                "Tavily indisponível/limite atingido (%d) — a avançar na cadeia de pesquisa.",
                resp.status_code,
            )
            record_search_provider_error(state, "tavily", f"erro {resp.status_code}", blocked=(resp.status_code in (401, 402, 403, 432, 433)))
            return [], True, True
        resp.raise_for_status()
        data = resp.json()
        results = [
            {
                "title": r.get("title", ""),
                "href": r.get("url", ""),
                "body": r.get("content", ""),
            }
            for r in data.get("results", [])
        ]
        clear_search_provider_error(state, "tavily")
        return results, False, False
    except Exception as exc:
        log.warning("Erro temporário no Tavily (%s) — a avançar na cadeia de pesquisa.", exc)
        return [], False, True


def search_exa(
    http: httpx.Client,
    query: str,
    search_type: str = "auto",
    state: dict | None = None,
) -> tuple[list[dict], bool, bool]:
    if not EXA_API_KEY:
        return [], True, False
    headers = {
        "x-api-key": EXA_API_KEY,
        "Content-Type": "application/json",
    }
    payload: dict = {
        "query": query,
        "numResults": 6,
        "contents": {"highlights": True},
    }
    if search_type:
        payload["type"] = search_type

    try:
        resp = http.post(
            "https://api.exa.ai/search",
            headers=headers,
            json=payload,
            timeout=15,
        )
        if resp.status_code == 400 and search_type and search_type != "auto":
            log.warning(
                "Exa rejeitou type='%s' (400) — a repetir com type='auto'.",
                search_type,
            )
            payload["type"] = "auto"
            resp = http.post(
                "https://api.exa.ai/search",
                headers=headers,
                json=payload,
                timeout=15,
            )
        if resp.status_code in (401, 402, 403, 429):
            log.warning(
                "Exa indisponível/limite atingido (%d) — a avançar na cadeia de pesquisa.",
                resp.status_code,
            )
            record_search_provider_error(state, "exa", f"erro {resp.status_code}", blocked=(resp.status_code in (401, 402, 403)))
            return [], True, True
        resp.raise_for_status()
        data = resp.json()
        results = []
        for r in data.get("results", []):
            highlights = r.get("highlights")
            if isinstance(highlights, list) and highlights:
                body = " ... ".join(str(h).strip() for h in highlights if str(h).strip())
            else:
                body = str(r.get("text") or r.get("summary") or "")
            results.append(
                {
                    "title": r.get("title") or "",
                    "href": r.get("url") or "",
                    "body": body,
                }
            )
        clear_search_provider_error(state, "exa")
        return results, False, False
    except Exception as exc:
        log.warning("Erro temporário na Exa (%s) — a avançar na cadeia de pesquisa.", exc)
        return [], False, True


def search_ddgs(query: str) -> tuple[list[dict], bool]:
    time.sleep(1.5)
    try:
        results = DDGS(timeout=6).text(
            query,
            region="pt-pt",
            max_results=6,
            backend="auto",
        )
        return results or [], False
    except Exception as exc:
        log.warning("Erro na pesquisa ddgs (%s): %s", query, exc)
        return [], True


def _clean_shopping_query(query: str) -> str:
    q = re.sub(r"\bpre[çc]o\s+Portugal\s+Espanha\b", "", query, flags=re.IGNORECASE)
    q = re.sub(r"\bpre[çc]o\b", "", q, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", q).strip()


def search_serpapi_shopping(
    http: httpx.Client,
    query: str,
    gl: str = "pt",
    hl: str = "pt",
    google_domain: str = "google.pt",
    state: dict | None = None,
) -> tuple[list[dict], bool, bool, bool]:
    """Devolve (enriched_items, disable_provider, had_error, was_cached)."""
    if not SERPAPI_API_KEY:
        return [], True, False, False

    clean_q = _clean_shopping_query(query)
    if not clean_q:
        return [], False, False, False

    params = {
        "engine": "google_shopping",
        "q": clean_q,
        "gl": gl,
        "hl": hl,
        "google_domain": google_domain,
        "api_key": SERPAPI_API_KEY,
    }
    try:
        resp = http.get("https://serpapi.com/search.json", params=params, timeout=20)
        if resp.status_code in (401, 403, 429):
            log.warning(
                "SerpApi indisponível/limite atingido (%d) — em pausa até às 00:00 UTC.",
                resp.status_code,
            )
            record_search_provider_error(
                state,
                "google_shopping",
                f"erro {resp.status_code}",
                blocked=True,
            )
            return [], True, True, False
        resp.raise_for_status()
        data = resp.json()
        meta = data.get("search_metadata") or {}
        was_cached = bool(meta.get("cached"))
        if data.get("error"):
            err_txt = str(data.get("error"))
            err_low = err_txt.lower()
            if "hasn't returned any results" in err_low or "no results" in err_low:
                clear_search_provider_error(state, "google_shopping")
                return [], False, False, was_cached
            disable = any(
                tok in err_low
                for tok in ("out of searches", "invalid api key", "quota", "limit", "account")
            )
            log.warning(
                "SerpApi devolveu erro (%s)%s.",
                err_txt[:160],
                " — em pausa até às 00:00 UTC" if disable else "",
            )
            record_search_provider_error(
                state,
                "google_shopping",
                "quota esgotada" if "out of searches" in err_low else err_txt[:40],
                blocked=disable,
            )
            return [], disable, True, False
        raw_items = data.get("shopping_results") or []
        enriched: list[dict] = []
        seen_stores: set[str] = set()

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if item.get("second_hand_condition"):
                continue

            store = str(item.get("source") or "").strip()
            store_norm = normalize_store_name(store)
            if not store_norm or any(bad in store_norm for bad in SHOPPING_EXCLUDED_STORES):
                continue

            title = str(item.get("title") or "").strip()
            ext_blob = normalize_text(
                " ".join(
                    [
                        title,
                        str(item.get("tag") or ""),
                        " ".join(str(x) for x in (item.get("extensions") or [])),
                    ]
                )
            )
            if any(uw in ext_blob for uw in SHOPPING_USED_WORDS):
                continue

            price_raw = str(item.get("price") or "").strip()
            if price_raw and NON_EUR_CURRENCY_RE.search(price_raw):
                continue
            extracted_val = item.get("extracted_price")
            price_num = (
                to_float(extracted_val, -1.0)
                if extracted_val is not None
                else to_float(price_raw, -1.0)
            )
            if not (0 < price_num < 50000):
                continue

            if store_norm in seen_stores:
                continue
            seen_stores.add(store_norm)

            price_str = f"{price_num:.2f} EUR"
            link = normalize_http_url(str(item.get("link") or item.get("product_link") or ""))
            delivery = str(item.get("delivery") or "").strip()
            body_parts = [f"Google Shopping ({gl.upper()})", f"Loja: {store}", f"Preço: {price_str}"]
            if delivery:
                body_parts.append(delivery)

            enriched.append(
                {
                    "title": f"{store} — {title}" if title else store,
                    "href": link or f"https://www.{google_domain}/shopping",
                    "body": " | ".join(body_parts),
                    "page_price": price_str,
                    "has_text_price": True,
                    "shopping_store": store,
                }
            )
            if len(enriched) >= 10:
                break

        clear_search_provider_error(state, "google_shopping")
        return enriched, False, False, was_cached
    except Exception as exc:
        log.warning("Erro temporário na SerpApi (%s) — a continuar sem Google Shopping.", exc)
        return [], False, True, False


def is_amazon_domain(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    host = urlparse(url).netloc.lower()
    return "amazon." in host or "amzn." in host


def is_amazon_history_domain(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    host = urlparse(url).netloc.lower()
    return any(dom in host for dom in AMAZON_HISTORY_DOMAINS)


def is_deal_aggregator_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    if not h:
        return False
    if any(dom in h for dom in TINYSEARCH_AGGREGATOR_DOMAINS):
        return True
    return bool(DEAL_AGGREGATOR_HOST_RE.search(h))


def is_non_retailer_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    if not h:
        return True
    if any(dom in h for dom in NON_RETAILER_DOMAINS):
        return True
    return is_deal_aggregator_host(h)


PRICE_COMPARATOR_DOMAINS = (
    "kuantokusta.pt",
    "idealo.",
    "precioreal.com",
    "kelkoo.",
    "twenga.",
    "shopmania.",
)


def is_price_comparator_domain(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    host = urlparse(url).netloc.lower()
    return any(dom in host for dom in PRICE_COMPARATOR_DOMAINS)


def is_independent_retailer_domain(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    if is_amazon_domain(url) or is_amazon_history_domain(url):
        return False
    host = urlparse(url).netloc.lower()
    if is_non_retailer_host(host):
        return False
    return True


def is_amazon_deal_context(final_url: str, asin: str | None, post_text: str = "") -> bool:
    if asin:
        return True
    if is_amazon_domain(final_url):
        return True
    if (not final_url or _is_shortener_url(final_url)) and post_text:
        norm = normalize_text(post_text)
        if any(tok in norm for tok in ("amazon.es", "#amazon", "na amazon", "en amazon")):
            return True
    return False


def classify_evidence_domains(
    enriched: list[dict],
    exclude_comparators: bool = False,
) -> tuple[int, int, int]:
    indep: set[str] = set()
    hist: set[str] = set()
    amz: set[str] = set()
    for r in enriched:
        if not (r.get("page_price") or r.get("has_text_price")):
            continue
        shop_store = str(r.get("shopping_store") or "").strip()
        if shop_store:
            st = normalize_store_name(shop_store)
            if not st:
                continue
            if is_amazon_history_store_name(st):
                hist.add(f"shop:{st}")
            elif is_plain_amazon_store_name(st):
                amz.add("amazon")
            elif not any(bad in st for bad in SHOPPING_EXCLUDED_STORES):
                indep.add(f"shop:{st}")
            continue
        href = str(r.get("href", ""))
        dom = urlparse(href).netloc.lower().removeprefix("www.")
        if not dom:
            continue
        if is_amazon_history_domain(href):
            hist.add(dom)
        elif is_amazon_domain(href):
            amz.add(dom)
        elif is_independent_retailer_domain(href):
            if exclude_comparators and is_price_comparator_domain(href):
                continue
            is_cat_e, pdp_e = _url_product_page_signals(href)
            if not is_cat_e and pdp_e > 0:
                indep.add(dom)
    return len(indep), len(hist), len(amz)


def count_relevant_independent_domains(
    enriched: list[dict],
    query: str,
    exclude_comparators: bool = False,
) -> int:
    clean_q = normalize_text(_clean_shopping_query(query))
    q_tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", clean_q)
        if len(tok) >= 3 and tok not in FP_STOPWORDS and tok not in ("preco", "portugal", "espanha")
    ]
    if not q_tokens:
        indep, _, _ = classify_evidence_domains(enriched, exclude_comparators=exclude_comparators)
        return indep

    code_tokens = {tok for tok in q_tokens if any(ch.isdigit() for ch in tok) and len(tok) >= 3}
    need_matches = 1 if len(q_tokens) <= 2 else 2
    rel_doms: set[str] = set()

    for r in enriched:
        if not (r.get("page_price") or r.get("has_text_price")):
            continue
        shop_store = str(r.get("shopping_store") or "").strip()
        if shop_store:
            st = normalize_store_name(shop_store)
            if st and not is_plain_amazon_store_name(st) and not is_amazon_history_store_name(st):
                rel_doms.add(f"shop:{st}")
            continue

        href = str(r.get("href", ""))
        if not is_independent_retailer_domain(href):
            continue
        if exclude_comparators and is_price_comparator_domain(href):
            continue
        is_cat_r, pdp_r = _url_product_page_signals(href)
        if is_cat_r or pdp_r <= 0:
            continue
        dom = urlparse(href).netloc.lower().removeprefix("www.")
        if not dom:
            continue

        blob = normalize_text(f"{r.get('title', '')} {href} {r.get('body', '')}")
        blob_tokens = set(re.findall(r"[a-z0-9]+", blob))
        if code_tokens and (code_tokens & blob_tokens):
            rel_doms.add(dom)
            continue
        matched = sum(1 for tok in set(q_tokens) if tok in blob_tokens)
        if matched >= need_matches:
            rel_doms.add(dom)

    return len(rel_doms)


SEARCH_ENGINE_HOST_RE = re.compile(
    r"(?:^|\.)(?:google\.[a-z.]+|bing\.com|duckduckgo\.com|search\.yahoo\.com|yandex\.[a-z.]+)$",
    re.IGNORECASE,
)


def is_search_engine_url(url: str) -> bool:
    if not _valid_http_url(url):
        return False
    try:
        host = urlparse(url).netloc.lower()
        return bool(host and SEARCH_ENGINE_HOST_RE.search(host))
    except Exception:
        return False


TRACKING_QUERY_PARAMS = frozenset(
    {
        "srsltid",
        "gclid",
        "fbclid",
        "gad_source",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "_gl",
        "_ga",
        "igsh",
        "igshid",
        "s_kwcid",
        "ef_id",
        "trk",
        "ref",
        "ref_",
    }
)


def strip_tracking_query_params(url: str) -> str:
    if not _valid_http_url(url) or "?" not in url:
        return url
    try:
        parsed = urlparse(url)
        pairs = parse_qsl(parsed.query, keep_blank_values=False)
        kept = [
            (k, v)
            for k, v in pairs
            if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
        ]
        if len(kept) == len(pairs):
            return url
        new_query = urlencode(kept, doseq=True)
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))
    except Exception:
        return url


def unwrap_direct_store_url(url: str) -> str:
    cur = normalize_http_url(url)
    if not _valid_http_url(cur):
        return ""
    for _ in range(3):
        changed = False
        try:
            parsed = urlparse(cur)
            host = parsed.netloc.lower()
            qs = parse_qs(parsed.query)
            if "google." in host:
                for param in ("q", "url", "adurl"):
                    vals = qs.get(param)
                    if vals:
                        cand = normalize_http_url(unquote(vals[0]).strip())
                        if _valid_http_url(cand) and cand != cur:
                            cur = cand
                            changed = True
                            break
            elif "duckduckgo.com" in host:
                vals = qs.get("uddg")
                if vals:
                    cand = normalize_http_url(unquote(vals[0]).strip())
                    if _valid_http_url(cand) and cand != cur:
                        cur = cand
                        changed = True
            if not changed:
                unwrapped = unwrap_affiliate_url(cur)
                if unwrapped != cur and _valid_http_url(unwrapped):
                    cur = unwrapped
                    changed = True
        except Exception:
            break
        if not changed:
            break
    return strip_tracking_query_params(cur)


PT_COM_DOMAINS = frozenset({"pcdiga.com"})
NON_EU_LOCALE_PATH_RE = re.compile(
    r"^/(?:us|en[-_]us|gb|uk|en[-_]gb|ca|en[-_]ca|fr[-_]ca|au|en[-_]au|nz|en[-_]nz|"
    r"br|pt[-_]br|mx|es[-_]mx|ar|es[-_]ar|cl|es[-_]cl|co|es[-_]co|pe|es[-_]pe|"
    r"jp|ja[-_]jp|cn|zh[-_]cn|kr|ko[-_]kr|in|en[-_]in)(?:/|$)",
    re.IGNORECASE,
)
PT_LOCALE_PATH_RE = re.compile(
    r"^/(?:pt(?:/pt)?|pt[-_]pt|en[-_]pt)(?:/|$)",
    re.IGNORECASE,
)
ES_LOCALE_PATH_RE = re.compile(
    r"^/(?:es(?:/es)?|es[-_]es)(?:/|$)",
    re.IGNORECASE,
)
SOFT_404_TITLE_RE = re.compile(
    r"\b(?:404|not\s+found|p[áa]gina\s+n[ãa]o\s+encontrada|p[áa]gina\s+no\s+encontrada|"
    r"n[ãa]o\s+encontrad[oa]|no\s+encontrad[oa]|error\s+404|page\s+introuvable|"
    r"pagina\s+non\s+trovata|seite\s+nicht\s+gefunden|producto\s+no\s+disponible|"
    r"produto\s+indispon[ií]vel)\b",
    re.IGNORECASE,
)
PT_LOCALIZABLE_TLDS = (".com.be", ".co.uk", ".es", ".com", ".eu", ".de", ".fr", ".it", ".nl", ".be")
PT_OWN_STORE_BRANDS = ("ikea", "decathlon", "leroy merlin", "jysk", "continente", "auchan", "worten", "fnac")


def _url_region_priority(url: str) -> int:
    """Devolve prioridade regional: 0=PT, 1=ES/Amazon.es, 2=outro EU EUR, 3=fora EUR."""
    if not _valid_http_url(url):
        return 3
    try:
        parsed = urlparse(url)
    except Exception:
        return 3
    dom = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.lower()
    if not dom:
        return 3
    if dom.endswith(SKIP_PRICE_TLDS) or dom in (
        "amazon.com",
        "amazon.co.uk",
        "amazon.ca",
        "amazon.com.br",
        "amazon.com.mx",
    ):
        return 3
    if NON_EU_LOCALE_PATH_RE.match(path):
        return 3
    if dom.endswith(".pt") or dom in PT_COM_DOMAINS or dom.startswith("pt."):
        return 0
    if PT_LOCALE_PATH_RE.match(path):
        return 0
    if dom.endswith(".es") or dom == "pccomponentes.com" or dom.startswith("es.") or ES_LOCALE_PATH_RE.match(path):
        return 1
    return 2


def _format_store_label(url: str) -> str:
    if not _valid_http_url(url):
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    dom = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.lower()
    if dom and not dom.endswith(".pt") and not NON_EU_LOCALE_PATH_RE.match(path) and PT_LOCALE_PATH_RE.match(path):
        return truncate_utf16(f"{dom}/pt", 28)
    return truncate_utf16(dom, 28)


def _build_pt_url_candidates(url: str) -> list[str]:
    if not _valid_http_url(url) or _url_region_priority(url) == 0:
        return []
    try:
        parsed = urlparse(url)
    except Exception:
        return []
    host = parsed.netloc.lower()
    dom = host.removeprefix("www.")
    path = parsed.path or "/"
    scheme = parsed.scheme or "https"
    cands: list[str] = []

    def _add(u: str) -> None:
        if u and u != url and u not in cands:
            cands.append(u)

    # 1. IKEA Portugal uses ikea.com/pt/pt/p/-<article_id>/ (resolves to PT slug if sold in PT)
    if dom == "ikea.com" or dom.endswith(".ikea.com"):
        m_id = re.search(r"/p/[^/]*?-((?:s)?\d{8})(?:/|$)", path, re.IGNORECASE)
        if m_id:
            _add(f"https://www.ikea.com/pt/pt/p/-{m_id.group(1).lower()}/")
        m_loc = re.match(r"^/[a-z]{2}/[a-z]{2}(/.*)$", path, re.IGNORECASE)
        if m_loc:
            _add(f"https://www.ikea.com/pt/pt{m_loc.group(1)}")
        return cands[:2]

    # 2. Global .com/.eu sites with locale path prefix (/es/es/, /en-us/, /us/en/, /es/, /de/, etc.)
    if not is_amazon_domain(url):
        m_two = re.match(r"^/([a-z]{2})/([a-z]{2})(/.*)$", path, re.IGNORECASE)
        if m_two and not (m_two.group(1).lower() == "pt" and m_two.group(2).lower() == "pt"):
            _add(f"{scheme}://{host}/pt/pt{m_two.group(3)}")
        else:
            m_hyph = re.match(r"^/([a-z]{2})([-_])([a-z]{2})(/.*)$", path, re.IGNORECASE)
            if m_hyph and not (m_hyph.group(1).lower() == "pt" and m_hyph.group(3).lower() == "pt"):
                sep = m_hyph.group(2)
                _add(f"{scheme}://{host}/pt{sep}pt{m_hyph.group(4)}")
            else:
                m_one = re.match(r"^/(?:es|en|de|fr|it|nl|be|us|uk|gb)(/.*)$", path, re.IGNORECASE)
                if m_one:
                    _add(f"{scheme}://{host}/pt{m_one.group(1)}")

    # 3. Domain TLD swap to .pt (e.g., fnac.es -> fnac.pt, samsonite.es -> samsonite.pt, worten.es -> worten.pt)
    if not is_amazon_domain(url) and not dom.endswith(".pt") and dom not in PT_COM_DOMAINS:
        for tld in PT_LOCALIZABLE_TLDS:
            if dom.endswith(tld):
                base_dom = dom[: -len(tld)]
                if base_dom and "." not in base_dom:
                    prefix = "www." if host.startswith("www.") else ""
                    _add(f"https://{prefix}{base_dom}.pt{path}")
                break

    return cands[:2]


def _try_localize_pt_url(
    http: httpx.Client,
    url: str,
    current_price: float | None = None,
) -> tuple[str, float | None]:
    """Tenta converter URL estrangeiro para variante .pt ou /pt/pt/ verificada por HTTP 200."""
    cands = _build_pt_url_candidates(url)
    if not cands:
        return url, current_price

    for cand in cands:
        try:
            resp = http.get(cand, timeout=4.0)
            if resp.status_code != 200:
                continue
            ct = str(resp.headers.get("content-type") or "").lower()
            if "text/html" not in ct:
                continue
            final_cand = unwrap_direct_store_url(str(resp.url)) or cand
            if _url_region_priority(final_cand) != 0:
                continue
            is_cat_cand, pdp_s_cand = _url_product_page_signals(final_cand)
            if is_cat_cand or pdp_s_cand <= 0:
                continue
            soup = BeautifulSoup(resp.text[:300000], "html.parser")
            title_tag = soup.find("title")
            title_txt = title_tag.get_text(" ", strip=True) if title_tag else ""
            if title_txt and SOFT_404_TITLE_RE.search(title_txt):
                continue

            new_price = current_price
            extracted = _extract_price_from_html_soup(soup)
            if extracted:
                nums = [
                    round(to_float(m, -1.0), 2)
                    for m in PRICE_RE.findall(extracted)
                    if 1.0 <= to_float(m, -1.0) < 50000
                ]
                if nums:
                    new_price = min(nums)

            log.info("[Manual] URL localizado para PT: %s -> %s", url, final_cand)
            return final_cand, new_price
        except Exception:
            continue

    return url, current_price


STORE_MATCH_ALIASES: dict[str, tuple[str, ...]] = {
    "eci": ("elcorteingles",),
    "elcorteingles": ("elcorteingles", "eci"),
    "rp": ("radiopopular",),
    "radiopopular": ("radiopopular",),
    "mm": ("mediamarkt", "darty"),
    "mediamarkt": ("mediamarkt", "darty"),
    "darty": ("mediamarkt", "darty"),
    "kk": ("kuantokusta",),
    "kuantokusta": ("kuantokusta",),
    "pcc": ("pccomponentes",),
    "pccomponentes": ("pccomponentes",),
    "sportzone": ("sprinter", "sportzone"),
    "sprinter": ("sprinter", "sportzone"),
    "ccc": ("camelcamelcamel",),
    "camel": ("camelcamelcamel",),
}


def _compact_store_token(name: str) -> str:
    norm = normalize_store_name(name or "")
    return re.sub(r"[^a-z0-9]", "", norm)


def _extract_verdict_store_keys(verdict: dict | None) -> set[str]:
    if not isinstance(verdict, dict):
        return set()
    keys: set[str] = set()

    def _add_raw(store_raw: str) -> None:
        c = _compact_store_token(store_raw)
        if len(c) < 2:
            return
        keys.add(c)
        for alias in STORE_MATCH_ALIASES.get(c, ()):
            keys.add(alias)

    raw_prices = verdict.get("precos_mercado_encontrados")
    if isinstance(raw_prices, list):
        for item in raw_prices:
            if isinstance(item, dict) and item.get("loja"):
                _add_raw(str(item.get("loja")))

    med_fontes = verdict.get("mediana_fontes")
    if isinstance(med_fontes, list):
        for entry in med_fontes:
            if isinstance(entry, str) and ":" in entry:
                _add_raw(entry.split(":", 1)[0])

    return keys


def _link_matches_verdict_stores(item: dict, store_keys: set[str], verdict: dict | None) -> bool:
    if not store_keys:
        return True
    url = str(item.get("url") or "")
    label = str(item.get("label") or "")
    parsed = urlparse(url)
    host_base = parsed.netloc.lower().removeprefix("www.")
    # Strip leading subdomains like shopping.mattel.com -> mattelcom, es.iherb.com -> iherbcom
    host_parts = [p for p in host_base.split(".") if p and p not in ("www", "m", "es", "pt", "en", "eu", "fr", "de", "it", "shop", "store", "shopping", "com", "net", "org")]
    cand_tokens = set()
    lbl_c = _compact_store_token(label)
    if len(lbl_c) >= 2:
        cand_tokens.add(lbl_c)
    host_c = re.sub(r"[^a-z0-9]", "", host_base.split(".")[0] if host_base else "")
    if len(host_c) >= 2:
        cand_tokens.add(host_c)
    for hp in host_parts:
        hc = re.sub(r"[^a-z0-9]", "", hp)
        if len(hc) >= 2:
            cand_tokens.add(hc)
    full_host_c = _compact_store_token(host_base)
    if len(full_host_c) >= 2:
        cand_tokens.add(full_host_c)

    if is_amazon_history_domain(url):
        fontes_c = _compact_store_token(str((verdict or {}).get("fontes") or ""))
        if bool((verdict or {}).get("minimo_historico_real")):
            return True
        if any(ct in fontes_c for ct in cand_tokens if len(ct) >= 4):
            return True

    for sk in store_keys:
        for ct in cand_tokens:
            if sk == ct:
                return True
            if len(sk) >= 4 and len(ct) >= 4 and (sk in ct or ct in sk):
                return True
    return False


def extract_store_links(
    enriched: list[dict],
    is_amazon_deal: bool = False,
    max_links: int = 5,
    query_hint: str = "",
) -> list[dict]:
    if not enriched or max_links <= 0:
        return []

    clean_hint = _clean_shopping_query(query_hint) if query_hint else ""
    hint_brand, hint_all, hint_dist = _extract_alt_product_tokens(clean_hint) if clean_hint else ("", set(), set())

    def _collect(only_priced: bool) -> list[dict]:
        candidates: list[tuple[tuple, str, str, str]] = []
        for r in enriched:
            if not isinstance(r, dict):
                continue
            has_p = bool(r.get("page_price") or r.get("has_text_price"))
            if only_priced and not has_p:
                continue

            raw_href = str(r.get("href") or "").strip()
            url = unwrap_direct_store_url(raw_href)
            if (
                not _valid_http_url(url)
                or any(ch.isspace() for ch in url)
                or is_image_url(url)
                or is_search_engine_url(url)
            ):
                continue

            parsed = urlparse(url)
            host = parsed.netloc.lower()
            dom = host.removeprefix("www.")
            if not dom or is_non_retailer_host(host):
                continue

            shop_store = str(r.get("shopping_store") or "").strip()
            if shop_store:
                st = normalize_store_name(shop_store)
                if not st or any(bad in st for bad in SHOPPING_EXCLUDED_STORES):
                    continue
                if is_amazon_deal and is_plain_amazon_store_name(st):
                    continue
                prio = 0 if is_amazon_history_store_name(st) else (2 if is_plain_amazon_store_name(st) else 1)
                label = truncate_utf16(shop_store, 26)
                dedup_key = f"store:{st}"
            else:
                if is_amazon_deal and is_amazon_domain(url):
                    continue
                if is_amazon_history_domain(url):
                    prio = 0
                elif is_independent_retailer_domain(url):
                    prio = 1
                elif is_amazon_domain(url):
                    prio = 2
                else:
                    continue
                label = _format_store_label(url)
                dedup_key = f"dom:{dom}"

            is_hist_dom = is_amazon_history_domain(url)
            is_cat_url, pdp_s = _url_product_page_signals(url)
            if (is_cat_url or pdp_s < 2) and not is_hist_dom:
                continue

            rel_hits = 0
            if clean_hint and not is_hist_dom and not shop_store:
                path_toks = set(re.findall(r"[a-z0-9]+", normalize_text(unquote(parsed.path))))
                title_toks = set(re.findall(r"[a-z0-9]+", normalize_text(str(r.get("title") or ""))))
                url_title_toks = path_toks | title_toks
                dist_hits = len(hint_dist & url_title_toks)
                brand_hit = bool(hint_brand and (hint_brand in url_title_toks or hint_brand in normalize_text(dom)))
                all_hits = len(hint_all & url_title_toks)
                if hint_dist and dist_hits == 0 and not brand_hit:
                    continue
                if not hint_dist and hint_all and all_hits == 0:
                    continue
                rel_hits = dist_hits * 2 + (1 if brand_hit else 0) + min(all_hits, 3)

            reg_prio = _url_region_priority(url)
            candidates.append(((0, prio, reg_prio, -pdp_s, -rel_hits), dedup_key, label, url))

        candidates.sort(key=lambda item: item[0])
        out: list[dict] = []
        seen_keys: set[str] = set()
        seen_urls: set[str] = set()
        for _rank_key, dedup_key, label, url in candidates:
            if dedup_key in seen_keys or url in seen_urls:
                continue
            seen_keys.add(dedup_key)
            seen_urls.add(url)
            out.append({"label": label, "url": url})
            if len(out) >= max_links:
                break
        return out

    priced_links = _collect(only_priced=True)
    if priced_links:
        return priced_links
    return _collect(only_priced=False)


def get_store_links(
    search_meta: dict | None,
    max_links: int = 5,
    verdict: dict | None = None,
) -> list[dict]:
    if not isinstance(search_meta, dict) or max_links <= 0:
        return []
    raw = search_meta.get("store_links")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen_urls: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        url = unwrap_direct_store_url(str(item.get("url") or "").strip())
        if not label or not _valid_http_url(url) or any(ch.isspace() for ch in url) or is_search_engine_url(url):
            continue
        host = urlparse(url).netloc.lower()
        if not host or is_non_retailer_host(host):
            continue
        if not is_amazon_history_domain(url):
            is_cat_u, pdp_u = _url_product_page_signals(url)
            if is_cat_u or pdp_u < 2:
                continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        out.append({"label": truncate_utf16(label, 28), "url": url})

    store_keys = _extract_verdict_store_keys(verdict)
    if store_keys and out:
        matched = [it for it in out if _link_matches_verdict_stores(it, store_keys, verdict)]
        if matched:
            return matched[:max_links]
        if isinstance(verdict, dict) and to_bool(verdict.get("imperdivel")):
            return []

    return out[:max_links]


HTML_CANONICAL_HREF_RE = re.compile(
    r"""<link\b[^>]*\brel=["']canonical["'][^>]*\bhref=["'](https?://[^"'\s>]+)["']"""
    r"""|<link\b[^>]*\bhref=["'](https?://[^"'\s>]+)["'][^>]*\brel=["']canonical["']""",
    re.IGNORECASE,
)
HTML_PRODUCT_MARKUP_RE = re.compile(
    r"""(?:"@type"\s*:\s*(?:"Product"|\[[^\]]*"Product"))"""
    r"""|(?:itemtype=["']https?://schema\.org/Product["'])"""
    r"""|(?:property=["']og:type["'][^>]*content=["'](?:og:)?product["'])"""
    r"""|(?:content=["'](?:og:)?product["'][^>]*property=["']og:type["'])"""
    r"""|(?:property=["']product:price:amount["'])""",
    re.IGNORECASE,
)
HTML_LISTING_MARKUP_RE = re.compile(
    r"""(?:"@type"\s*:\s*(?:"(?:CollectionPage|SearchResultsPage)"|\[[^\]]*"(?:CollectionPage|SearchResultsPage)"))"""
    r"""|(?:itemtype=["']https?://schema\.org/(?:CollectionPage|SearchResultsPage)["'])""",
    re.IGNORECASE,
)


def verify_store_links_before_send(
    http: httpx.Client,
    search_meta: dict | None,
    verdict: dict | None = None,
    max_links: int = 5,
) -> list[dict]:
    """Valida e canonicaliza links de lojas antes de enviar ao Telegram (resolve 301/302 e descarta 404/soft-404/categorias/coleções)."""
    links = get_store_links(search_meta, max_links=max_links, verdict=verdict)
    if not links:
        return []

    verified: list[dict] = []
    seen_final: set[str] = set()

    for item in links:
        url = unwrap_direct_store_url(str(item.get("url") or "").strip())
        if not _valid_http_url(url):
            continue
        if is_amazon_history_domain(url):
            if url not in seen_final:
                seen_final.add(url)
                verified.append({"label": item["label"], "url": url})
            continue

        final_url = url
        keep = True
        try:
            with http.stream("GET", url, timeout=3.5) as resp:
                code = int(resp.status_code)
                if code in (404, 410):
                    keep = False
                elif code == 200:
                    final_url = unwrap_direct_store_url(str(resp.url)) or url
                    final_host = urlparse(final_url).netloc.lower()
                    pdp_f = 0
                    if not final_host or is_non_retailer_host(final_host):
                        keep = False
                    else:
                        is_cat_f, pdp_f = _url_product_page_signals(final_url)
                        if is_cat_f or pdp_f < 2:
                            keep = False
                    if keep and "text/html" in str(resp.headers.get("content-type") or "").lower():
                        chunks: list[str] = []
                        read_len = 0
                        for chunk in resp.iter_text():
                            chunks.append(chunk)
                            read_len += len(chunk)
                            if read_len >= 131072:
                                break
                        head_html = "".join(chunks)
                        m_title = re.search(r"<title[^>]*>(.*?)</title>", head_html, re.IGNORECASE | re.DOTALL)
                        if m_title:
                            t_clean = html.unescape(" ".join(m_title.group(1).split()))
                            if t_clean and SOFT_404_TITLE_RE.search(t_clean):
                                keep = False
                        if keep:
                            m_canon = HTML_CANONICAL_HREF_RE.search(head_html)
                            if m_canon:
                                canon_u = unwrap_direct_store_url(html.unescape(m_canon.group(1) or m_canon.group(2) or ""))
                                if _valid_http_url(canon_u):
                                    is_cat_c, pdp_c = _url_product_page_signals(canon_u)
                                    if is_cat_c or pdp_c < 2:
                                        keep = False
                        if keep:
                            has_prod = bool(HTML_PRODUCT_MARKUP_RE.search(head_html))
                            has_list = bool(HTML_LISTING_MARKUP_RE.search(head_html))
                            if has_list and not has_prod:
                                keep = False
        except Exception:
            # Timeout / WAF / network glitch on a valid store -> keep cleaned URL
            keep = True

        if not keep:
            log.info("Link de loja descartado antes do Telegram (404/soft-404/categoria): %s -> %s", url, final_url)
            continue
        if final_url in seen_final:
            continue
        seen_final.add(final_url)
        new_label = _format_store_label(final_url) if final_url != url else item["label"]
        verified.append({"label": new_label or item["label"], "url": final_url})

    if isinstance(search_meta, dict):
        search_meta["store_links"] = verified
    return verified


def _merge_enriched_results(
    base: list[dict],
    incoming: list[dict],
    max_items: int = 12,
    prefer_incoming_order: bool = False,
) -> list[dict]:
    items = (list(incoming) + list(base)) if prefer_incoming_order else (list(base) + list(incoming))
    by_key: dict[str, dict] = {}
    order: list[str] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        raw_href = str(item.get("href") or "").strip()
        canon_url = unwrap_direct_store_url(raw_href) or raw_href
        shop_store = str(item.get("shopping_store") or "").strip()
        if canon_url:
            key = f"url:{canon_url.lower()}"
        elif shop_store:
            key = f"shop:{normalize_store_name(shop_store)}:{item.get('page_price') or ''}"
        else:
            key = f"title:{normalize_text(str(item.get('title') or ''))[:80]}"

        prev = by_key.get(key)
        if prev is None:
            by_key[key] = item
            order.append(key)
        else:
            prev_has_p = bool(prev.get("page_price") or prev.get("has_text_price"))
            cur_has_p = bool(item.get("page_price") or item.get("has_text_price"))
            if (cur_has_p and not prev_has_p) or (item.get("page_price") and not prev.get("page_price")):
                by_key[key] = item

    deduped = [by_key[k] for k in order]

    def _rank(r: dict) -> int:
        has_p = bool(r.get("page_price") or r.get("has_text_price"))
        shop_store = str(r.get("shopping_store") or "").strip()
        if shop_store and has_p:
            st = normalize_store_name(shop_store)
            return 2 if is_plain_amazon_store_name(st) else 1
        href = str(r.get("href") or "")
        if has_p and is_amazon_history_domain(href):
            return 0
        if has_p and is_independent_retailer_domain(href):
            return 1
        if has_p:
            return 2
        return 3

    if prefer_incoming_order:
        priced = [r for r in deduped if r.get("page_price") or r.get("has_text_price")]
        unpriced = [r for r in deduped if not (r.get("page_price") or r.get("has_text_price"))]
        return (priced + unpriced)[:max_items]

    deduped.sort(key=_rank)
    return deduped[:max_items]


def _format_compact_evidence(enriched: list[dict], header_line: str) -> str:
    compact_lines: list[str] = [header_line]
    priced_added = 0
    fallback_lines: list[str] = []

    def _sort_key(r: dict) -> int:
        has_p = bool(r.get("page_price") or r.get("has_text_price"))
        shop_store = str(r.get("shopping_store") or "").strip()
        if shop_store and has_p:
            st = normalize_store_name(shop_store)
            if is_plain_amazon_store_name(st):
                return 2
            return 1
        href = str(r.get("href", ""))
        if has_p and is_amazon_history_domain(href):
            return 0
        if has_p and is_independent_retailer_domain(href):
            return 1
        if has_p:
            return 2
        return 3

    for r in sorted(enriched, key=_sort_key):
        title = r.get("title", "")
        href = r.get("href", "")
        body = r.get("body", "")
        page_price = r.get("page_price")
        has_text_price = bool(r.get("has_text_price"))
        shop_store = str(r.get("shopping_store") or "").strip()

        dom = f"Google Shopping: {shop_store}" if shop_store else (urlparse(href).netloc.lower().removeprefix("www.") or "?")
        short_title = " ".join(title.split())[:95]
        if shop_store and page_price:
            price_tag = f" [{page_price}]"
        elif page_price and r.get("tinyfetch_price"):
            price_tag = f" [TinyFetch: {page_price}]"
        elif page_price:
            price_tag = f" [JSON-LD: {page_price}]"
        else:
            found_prices = list(dict.fromkeys(PRICE_RE.findall(f"{title} {body}")))[:3]
            price_tag = f" [{', '.join(found_prices)}]" if found_prices else ""

        if page_price or has_text_price:
            if priced_added < 10:
                excerpt = extract_price_excerpt(body, 280)
                compact_lines.append(f"- {dom} | {short_title}{price_tag} | {excerpt}")
                priced_added += 1
        elif len(fallback_lines) < 2:
            fallback_lines.append(
                f"- {dom} | {short_title} | {extract_price_excerpt(body, 160)}"
            )

    if priced_added == 0:
        compact_lines.extend(fallback_lines)

    return "\n".join(compact_lines)[:3800]


def _enrich_search_results(
    http: httpx.Client,
    results: list[dict],
    source: str,
    used_query: str,
    provider_state: dict | None = None,
    state: dict | None = None,
    cfg: dict | None = None,
    search_meta: dict | None = None,
    target_indep: int = 2,
    allow_tinyfetch: bool = False,
    exclude_comparators_for_target: bool = False,
) -> tuple[list[dict], str, int, int]:
    enriched: list[dict] = []
    fetch_attempts = 0
    priced_count = 0
    jsonld_hits = 0

    filtered_results: list[dict] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        href_raw = str(r.get("href") or "").strip()
        if _valid_http_url(href_raw) and not is_amazon_history_domain(href_raw):
            parsed_raw = urlparse(href_raw)
            h_low = parsed_raw.netloc.lower()
            if h_low and is_non_retailer_host(h_low):
                continue
            if parsed_raw.path.lower().endswith(SKIP_PRICE_EXTS):
                continue
            is_cat_raw, pdp_raw = _url_product_page_signals(href_raw)
            if is_cat_raw or pdp_raw <= 0:
                continue
        filtered_results.append(r)

    for r in filtered_results[:6]:
        title = r.get("title", "")
        href = unwrap_direct_store_url(str(r.get("href") or "").strip()) or str(r.get("href") or "").strip()
        body = r.get("body", "")
        has_text_price = bool(PRICE_RE.search(f"{title} {body}"))
        page_price = None
        url_verified = False
        if fetch_attempts < 3 and not has_text_price and is_price_page_fetchable(href):
            is_cat_html, pdp_s_html = _url_product_page_signals(href)
            if not is_cat_html and pdp_s_html > 0:
                fetch_attempts += 1
                page_price, resolved_href, is_broken = fetch_page_price_and_meta(http, href)
                if is_broken:
                    log.info("Ignorado resultado com URL inválido/redirecionado para categoria: %s -> %s", href, resolved_href)
                    continue
                if resolved_href:
                    href = resolved_href
                    url_verified = True
                if page_price:
                    jsonld_hits += 1

        if page_price or has_text_price:
            priced_count += 1

        enriched.append(
            {
                "title": title,
                "href": href,
                "body": body,
                "page_price": page_price,
                "has_text_price": has_text_price,
                "url_verified": url_verified,
            }
        )

    if allow_tinyfetch and enriched:
        indep_now, _hist_now, _amz_now = classify_evidence_domains(
            enriched, exclude_comparators=exclude_comparators_for_target
        )
        if indep_now < target_indep:
            tf_candidates: list[tuple[int, int, str]] = []
            for idx, item in enumerate(enriched):
                if item.get("page_price") or item.get("has_text_price"):
                    continue
                href = str(item.get("href") or "").strip()
                if not is_tinyfetch_price_fetchable(href, allow_amazon=False):
                    continue
                is_cat, pdp_s = _url_product_page_signals(href)
                if is_cat or pdp_s <= 0:
                    continue
                tf_candidates.append((0, -pdp_s, href))
            if tf_candidates:
                tf_candidates.sort()
                tf_urls = [u for _c, _p, u in tf_candidates[:3]]
                tf_prices = fetch_tinyfetch_prices(
                    http=http,
                    urls=tf_urls,
                    provider_state=provider_state,
                    state=state,
                    cfg=cfg,
                    search_meta=search_meta,
                )
                if tf_prices:
                    for item in enriched:
                        if item.get("page_price") or item.get("has_text_price"):
                            continue
                        href = str(item.get("href") or "").strip()
                        canon = unwrap_direct_store_url(href) or href
                        tf_p = tf_prices.get(href) or tf_prices.get(canon)
                        if tf_p:
                            item["page_price"] = tf_p
                            item["tinyfetch_price"] = True
                            priced_count += 1
                            jsonld_hits += 1

    compact = _format_compact_evidence(enriched, f"Q1 [{source}]: {used_query}")
    return enriched, compact, priced_count, jsonld_hits


def _run_amazon_history_search(
    http: httpx.Client,
    hist_query: str,
    provider_state: dict,
    providers: list[str],
    exa_search_type: str,
    search_stats: dict,
    state: dict | None = None,
    cfg: dict | None = None,
) -> tuple[list[dict], str, int]:
    for provider in providers:
        p_state = provider_state.setdefault(provider, {"disabled": False})
        if p_state.get("disabled"):
            continue

        cap = get_search_provider_cap(provider, cfg)
        if cap > 0 and provider in ("tinysearch", "tavily", "exa"):
            t_cnt, _m_cnt = get_search_usage_counts(state, provider)
            if t_cnt >= cap:
                log.info("Pesquisa [%s] no teto diário (%d/%d) — a avançar na cadeia.", provider, t_cnt, cap)
                p_state["disabled"] = True
                continue

        search_stats["calls"] += 1
        if hist_query not in search_stats["queries"]:
            search_stats["queries"].append(hist_query)

        if provider == "tinysearch":
            ts_loc = str((cfg or {}).get("tinysearch_location", "PT")).strip() or "PT"
            ts_lang = str((cfg or {}).get("tinysearch_language", "pt")).strip() or "pt"
            results, disable, err = search_tinysearch(
                http,
                hist_query,
                location=ts_loc,
                language=ts_lang,
                purpose="Encontrar histórico de preços em EUR na Amazon.es (CamelCamelCamel, Keepa, Savemoney) para este produto.",
                state=state,
                exclude_domains=TINYSEARCH_AGGREGATOR_DOMAINS,
            )
            if disable:
                p_state["disabled"] = True
        elif provider == "tavily":
            results, disable, err = search_tavily(http, hist_query, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "exa":
            results, disable, err = search_exa(http, hist_query, search_type=exa_search_type, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "ddgs":
            results, err = search_ddgs(hist_query)
        else:
            continue

        if err:
            continue

        if provider not in search_stats.setdefault("sources", []):
            search_stats["sources"].append(provider)
        usage_tag = ""
        if provider in ("tinysearch", "tavily", "exa", "ddgs"):
            t_cnt, m_cnt = increment_search_usage(state, provider)
            badge = format_provider_usage_badge(provider, t_cnt, m_cnt, cap)
            if badge:
                search_stats.setdefault("source_usage", {})[provider] = badge
                usage_tag = f" [{badge}]"

        if not results:
            log.info("Pesquisa histórico Amazon [%s] '%s' -> 0 resultados%s", provider, hist_query, usage_tag)
            continue

        enriched, _compact, priced_count, jsonld_hits = _enrich_search_results(
            http, results, provider, hist_query
        )
        indep_c, hist_c, _amz_c = classify_evidence_domains(enriched)
        log.info(
            "Pesquisa histórico Amazon [%s] '%s' -> %d resultados (%d histórico, %d retalhistas)%s",
            provider,
            hist_query,
            len(enriched),
            hist_c,
            indep_c,
            usage_tag,
        )
        if hist_c >= 1 or indep_c >= 1:
            return enriched, provider, jsonld_hits

    return [], "", 0


def run_web_search(
    http: httpx.Client,
    post_text: str,
    provider_state: dict,
    search_providers: list[str] | None = None,
    exa_search_type: str = "auto",
    asin: str | None = None,
    is_amazon_brand: bool = False,
    is_amazon_deal: bool = False,
    state: dict | None = None,
    cfg: dict | None = None,
    allow_serpapi: bool = False,
    min_indep_override: int | None = None,
) -> tuple[list[dict], str, dict]:
    primary_query, short_query = build_search_queries(post_text)
    base_query = build_base_search_query(post_text)
    amz_deal = bool(is_amazon_deal or asin)
    search_stats: dict = {
        "calls": 0,
        "results": 0,
        "sources": [],
        "source_usage": {},
        "jsonld_hits": 0,
        "had_error": False,
        "queries": [],
        "is_amazon_deal": amz_deal,
        "has_amazon_history": False,
        "independent_priced_domains": 0,
        "history_priced_domains": 0,
        "amazon_priced_domains": 0,
        "store_links": [],
    }
    if not primary_query and not asin:
        return [], "", search_stats

    ddgs_queries = [primary_query] if primary_query else []
    if base_query and base_query.lower() not in {q.lower() for q in ddgs_queries}:
        ddgs_queries.append(base_query)
    if short_query and short_query.lower() not in {q.lower() for q in ddgs_queries}:
        ddgs_queries.append(short_query)
    if is_amazon_brand and asin:
        asin_query = f"{asin} amazon.es preço"
        if asin_query.lower() not in {q.lower() for q in ddgs_queries}:
            ddgs_queries.append(asin_query)

    providers = search_providers or ["tinysearch", "tavily", "exa", "ddgs"]
    cfg_min_indep = max(1, int((cfg or {}).get("search_min_independent_domains", 2) or 2))
    if isinstance(min_indep_override, int) and min_indep_override > 0:
        cfg_min_indep = max(cfg_min_indep, min_indep_override)
    target_indep = 1 if is_amazon_brand else cfg_min_indep
    enriched: list[dict] = []
    compact = ""
    jsonld_hits = 0
    had_any_error = False
    any_clean_response = False
    indep_cnt, hist_cnt, amz_cnt = 0, 0, 0
    rel_indep_cnt = 0

    if primary_query:
        enough_evidence = False
        for provider in providers:
            p_state = provider_state.setdefault(provider, {"disabled": False})
            if p_state.get("disabled"):
                continue

            cap = get_search_provider_cap(provider, cfg)
            if cap > 0 and provider in ("tinysearch", "tavily", "exa"):
                t_cnt, _m_cnt = get_search_usage_counts(state, provider)
                if t_cnt >= cap:
                    log.info("Pesquisa [%s] no teto diário (%d/%d) — a avançar na cadeia.", provider, t_cnt, cap)
                    p_state["disabled"] = True
                    continue

            if provider == "ddgs":
                queries_for_provider = ddgs_queries
            elif provider == "tinysearch":
                queries_for_provider = [primary_query]
                if base_query:
                    queries_for_provider.append(base_query)
            else:
                if base_query and search_stats["calls"] > 0 and min(indep_cnt, rel_indep_cnt) == 0:
                    queries_for_provider = [base_query]
                else:
                    queries_for_provider = [primary_query]

            for query in queries_for_provider:
                search_stats["calls"] += 1
                if query not in search_stats["queries"]:
                    search_stats["queries"].append(query)

                if provider == "tinysearch":
                    ts_loc = str((cfg or {}).get("tinysearch_location", "PT")).strip() or "PT"
                    ts_lang = str((cfg or {}).get("tinysearch_language", "pt")).strip() or "pt"
                    ts_excl = list(TINYSEARCH_EXCLUDE_DOMAINS)
                    if amz_deal and not is_amazon_brand:
                        ts_excl.extend(["amazon.es", "amazon.com"])
                    results, disable, err = search_tinysearch(
                        http,
                        query,
                        location=ts_loc,
                        language=ts_lang,
                        purpose="Encontrar preços atuais em EUR em lojas online de Portugal e Espanha para comparar o preço habitual de mercado deste produto.",
                        state=state,
                        exclude_domains=ts_excl,
                    )
                    if disable:
                        p_state["disabled"] = True
                elif provider == "tavily":
                    results, disable, err = search_tavily(http, query, state=state)
                    if disable:
                        p_state["disabled"] = True
                elif provider == "exa":
                    results, disable, err = search_exa(http, query, search_type=exa_search_type, state=state)
                    if disable:
                        p_state["disabled"] = True
                elif provider == "ddgs":
                    results, err = search_ddgs(query)
                else:
                    continue

                if err:
                    had_any_error = True
                    break

                any_clean_response = True
                if provider not in search_stats["sources"]:
                    search_stats["sources"].append(provider)
                usage_tag = ""
                if provider in ("tinysearch", "tavily", "exa", "ddgs"):
                    t_cnt, m_cnt = increment_search_usage(state, provider)
                    badge = format_provider_usage_badge(provider, t_cnt, m_cnt, cap)
                    if badge:
                        search_stats["source_usage"][provider] = badge
                        usage_tag = f" [{badge}]"

                if not results:
                    log.info("Pesquisa web [%s] '%s' -> 0 resultados%s", provider, query, usage_tag)
                    continue

                excl_comp = bool(amz_deal and not is_amazon_brand)
                prov_enriched, _prov_compact, priced_count, prov_jsonld_hits = _enrich_search_results(
                    http,
                    results,
                    provider,
                    query,
                    provider_state=provider_state,
                    state=state,
                    cfg=cfg,
                    search_meta=search_stats,
                    target_indep=target_indep,
                    allow_tinyfetch=True,
                    exclude_comparators_for_target=excl_comp,
                )
                jsonld_hits += prov_jsonld_hits
                enriched = _merge_enriched_results(enriched, prov_enriched, max_items=12)
                indep_cnt, hist_cnt, amz_cnt = classify_evidence_domains(enriched)
                stop_indep_cnt, _, _ = classify_evidence_domains(enriched, exclude_comparators=excl_comp)
                rel_indep_cnt = count_relevant_independent_domains(
                    enriched, primary_query, exclude_comparators=excl_comp
                )
                if base_query:
                    rel_indep_cnt = max(
                        rel_indep_cnt,
                        count_relevant_independent_domains(enriched, base_query, exclude_comparators=excl_comp),
                    )
                qual_indep = min(stop_indep_cnt, rel_indep_cnt)
                log.info(
                    "Pesquisa web [%s] '%s' -> %d resultados (%d com preço | acumulado: %d/%d lojas indep. relevantes)%s",
                    provider,
                    query,
                    len(prov_enriched),
                    priced_count,
                    qual_indep,
                    target_indep,
                    usage_tag,
                )
                if qual_indep >= target_indep or (is_amazon_brand and hist_cnt >= 1):
                    enough_evidence = True
                    break

            if enough_evidence:
                break

    stop_indep_cnt = indep_cnt
    if enriched:
        excl_comp = bool(amz_deal and not is_amazon_brand)
        header = f"Q1 [{', '.join(search_stats['sources'])}]: {search_stats['queries'][-1]}"
        compact = _format_compact_evidence(enriched, header)
        indep_cnt, hist_cnt, amz_cnt = classify_evidence_domains(enriched)
        stop_indep_cnt, _, _ = classify_evidence_domains(enriched, exclude_comparators=excl_comp)
        rel_indep_cnt = count_relevant_independent_domains(
            enriched, primary_query, exclude_comparators=excl_comp
        )
        if base_query:
            rel_indep_cnt = max(
                rel_indep_cnt,
                count_relevant_independent_domains(enriched, base_query, exclude_comparators=excl_comp),
            )

    serp_state = provider_state.setdefault("serpapi", {"disabled": (not bool(SERPAPI_API_KEY)) or is_search_provider_blocked(state, "google_shopping")})
    if allow_serpapi and min(stop_indep_cnt, rel_indep_cnt) < target_indep and primary_query and not serp_state.get("disabled"):
        serp_cap = int((cfg or {}).get("serpapi_daily_cap", 8))
        utc_day_start = get_utc_day_start_ts()
        serp_usage = (
            [t for t in state.get("serpapi_usage", []) if to_float(t, 0.0) >= utc_day_start]
            if isinstance(state, dict)
            else []
        )
        if isinstance(state, dict):
            state["serpapi_usage"] = serp_usage
        shop_query = _clean_shopping_query(primary_query)
        if is_low_signal_search_query(shop_query):
            log.info(
                "Google Shopping [serpapi] ignorado (query sem produto identificável: '%s').",
                shop_query,
            )
        elif len(serp_usage) < serp_cap:
            gl = str((cfg or {}).get("serpapi_gl", "pt")).strip().lower() or "pt"
            hl = str((cfg or {}).get("serpapi_hl", "pt")).strip().lower() or "pt"
            g_dom = str((cfg or {}).get("serpapi_google_domain", "google.pt")).strip().lower() or "google.pt"
            search_stats["calls"] += 1
            if shop_query and shop_query not in search_stats["queries"]:
                search_stats["queries"].append(shop_query)
            shop_enriched, disable_serp, serp_err, was_cached = search_serpapi_shopping(
                http,
                shop_query,
                gl=gl,
                hl=hl,
                google_domain=g_dom,
                state=state,
            )
            if disable_serp:
                serp_state["disabled"] = True
            if not serp_err:
                any_clean_response = True
                if isinstance(state, dict) and not was_cached:
                    serp_usage.append(time.time())
                    state["serpapi_usage"] = serp_usage
                    _gs_t, gs_m = increment_search_usage(state, "google_shopping")
                else:
                    _gs_t, gs_m = get_search_usage_counts(state, "google_shopping")
                gs_badge = format_provider_usage_badge("google_shopping", len(serp_usage), max(gs_m, len(serp_usage)), serp_cap)
                if gs_badge:
                    search_stats["source_usage"]["google_shopping"] = gs_badge
                s_indep, _s_hist, _s_amz = classify_evidence_domains(shop_enriched)
                log.info(
                    "Pesquisa Google Shopping [serpapi] '%s' -> %d loja(s) (%d independentes, %s%s)",
                    shop_query,
                    len(shop_enriched),
                    s_indep,
                    gs_badge or f"{len(serp_usage)}/{serp_cap} hoje",
                    ", cache" if was_cached else "",
                )
                if (not was_cached) or shop_enriched:
                    if "google_shopping" not in search_stats["sources"]:
                        search_stats["sources"].append("google_shopping")
                if shop_enriched:
                    enriched = _merge_enriched_results(
                        enriched, shop_enriched, max_items=12, prefer_incoming_order=True
                    )
                    header = f"Q1 [{', '.join(search_stats['sources'])}]: {shop_query}"
                    compact = _format_compact_evidence(enriched, header)
                    indep_cnt, hist_cnt, amz_cnt = classify_evidence_domains(enriched)
        else:
            log.info(
                "Google Shopping [serpapi] no teto diário (%d/%d) — a saltar reforço.",
                len(serp_usage),
                serp_cap,
            )

    if amz_deal and indep_cnt == 0 and hist_cnt == 0:
        if asin:
            hist_query = f"{asin} camelcamelcamel keepa savemoney historico precio amazon.es"
        else:
            core = (short_query or primary_query).replace("preço Portugal Espanha", "").replace("preço", "").strip()
            hist_query = f"{core} camelcamelcamel keepa historico preco amazon.es".strip()

        if hist_query:
            hist_enriched, hist_source, hist_jsonld = _run_amazon_history_search(
                http, hist_query, provider_state, providers, exa_search_type, search_stats, state=state, cfg=cfg
            )
            if hist_enriched:
                enriched = _merge_enriched_results(
                    enriched, hist_enriched, max_items=12, prefer_incoming_order=True
                )
                jsonld_hits += hist_jsonld
                if hist_source and hist_source not in search_stats["sources"]:
                    search_stats["sources"].append(hist_source)
                header = f"Q1 [{', '.join(search_stats['sources'])}]: {search_stats['queries'][-1]}"
                compact = _format_compact_evidence(enriched, header)
                indep_cnt, hist_cnt, amz_cnt = classify_evidence_domains(enriched)

    if not enriched:
        search_stats["had_error"] = had_any_error and not any_clean_response
        return [], "", search_stats

    search_stats["results"] = len(enriched)
    search_stats["jsonld_hits"] = jsonld_hits
    search_stats["had_error"] = False
    search_stats["independent_priced_domains"] = indep_cnt
    search_stats["history_priced_domains"] = hist_cnt
    search_stats["amazon_priced_domains"] = amz_cnt
    search_stats["has_amazon_history"] = hist_cnt > 0
    search_stats["store_links"] = extract_store_links(
        enriched, is_amazon_deal=amz_deal, max_links=5, query_hint=primary_query
    )

    return enriched, compact, search_stats


REVIEW_QTY_SUFFIX_RE = re.compile(
    r"(?:,|\(|\-|\s)+(?:\d+\s*(?:x(?:\b|\s*\d)|un\.?(?!\w)|unidade(?:s)?\b|pack\b|pcs\b|pe[çc]as\b|c[áa]psulas\b|latas\b|garrafas\b|rolos\b|sacos\b|barritas\b)"
    r"|pack\s*(?:de\s*)?\d+(?:\b|x\b|x\s*\d)|\d+\s*(?:ml|cl|l|g|kg)\b(?:\s*x\s*\d+\b)?)[^,]*$",
    re.IGNORECASE,
)


def build_stage2_price_query(cand: dict) -> str:
    s1 = cand.get("stage1_verdict") or {}
    prod = str(s1.get("produto") or "").strip()
    if not prod:
        return ""
    cleaned = SINGLE_UNIT_PAREN_RE.sub(" ", prod)
    cleaned = re.sub(r"[|•]+", " ", cleaned)
    words = _clean_query_line(cleaned)
    if len(words) < 2:
        words = [w for w in re.sub(r"[^\w\s\-'.+/]", " ", cleaned).split() if w]
    if len(words) < 2:
        return ""
    core = " ".join(words[:9]).strip()
    return sanitize_search_query(f"{core} preço Portugal Espanha")


def reinforce_stage2_price_evidence(
    http: httpx.Client,
    cand: dict,
    provider_state: dict,
    state: dict | None,
    cfg: dict | None,
) -> bool:
    """Reforça pesquisa de preços antes da 2.ª auditoria usando etapa_1.produto quando faltam retalhistas (< min_market_sources)."""
    if cand.get("stage2_price_reinforced"):
        return False
    cand["stage2_price_reinforced"] = True

    cfg_d = cfg if isinstance(cfg, dict) else {}
    min_mkt = max(1, int(cfg_d.get("min_market_sources", 2) or 2))
    s_meta = cand.setdefault("search_meta", {})
    if not isinstance(s_meta, dict):
        s_meta = {}
        cand["search_meta"] = s_meta

    indep_now = int(s_meta.get("independent_priced_domains", 0) or 0)
    if indep_now >= min_mkt:
        return False

    query = build_stage2_price_query(cand)
    if not query:
        return False

    prev_queries = [str(q).strip().lower() for q in (s_meta.get("queries") or []) if str(q).strip()]
    if query.lower() in prev_queries:
        return False

    providers = get_search_providers(cfg_d)
    exa_type = str(cfg_d.get("exa_search_type", "lite")).strip().lower()
    is_amz_deal = bool(cand.get("is_amazon_deal") or cand.get("asin"))
    is_amz_brand = bool(cand.get("is_amazon_brand"))

    for provider in providers:
        p_state = provider_state.setdefault(provider, {"disabled": False})
        if p_state.get("disabled"):
            continue
        cap = get_search_provider_cap(provider, cfg_d)
        if cap > 0 and provider in ("tinysearch", "tavily", "exa"):
            t_cnt, _m_cnt = get_search_usage_counts(state, provider)
            if t_cnt >= cap:
                p_state["disabled"] = True
                continue

        if provider == "tinysearch":
            ts_loc = str(cfg_d.get("tinysearch_location", "PT")).strip() or "PT"
            ts_lang = str(cfg_d.get("tinysearch_language", "pt")).strip() or "pt"
            ts_excl = list(TINYSEARCH_EXCLUDE_DOMAINS)
            if is_amz_deal and not is_amz_brand:
                ts_excl.extend(["amazon.es", "amazon.com"])
            results, disable, err = search_tinysearch(
                http,
                query,
                location=ts_loc,
                language=ts_lang,
                purpose="Encontrar preços atuais em EUR em lojas online de Portugal e Espanha para validar o preço habitual deste produto exato.",
                state=state,
                exclude_domains=ts_excl,
            )
            if disable:
                p_state["disabled"] = True
        elif provider == "tavily":
            results, disable, err = search_tavily(http, query, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "exa":
            results, disable, err = search_exa(http, query, search_type=exa_type, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "ddgs":
            results, err = search_ddgs(query)
        else:
            continue

        if err:
            continue

        s_meta.setdefault("queries", []).append(query)
        s_meta["calls"] = int(s_meta.get("calls", 0) or 0) + 1
        badge = ""
        if provider in ("tinysearch", "tavily", "exa", "ddgs"):
            t_cnt, m_cnt = increment_search_usage(state, provider)
            badge = format_provider_usage_badge(provider, t_cnt, m_cnt, cap)
        if provider not in s_meta.setdefault("sources", []):
            s_meta["sources"].append(provider)
        if badge:
            s_meta.setdefault("source_usage", {})[provider] = badge

        if not results:
            log.info(
                "Reforço 2.ª auditoria [%s] '%s' -> 0 resultados%s",
                provider,
                query,
                f" [{badge}]" if badge else "",
            )
            return False

        prov_enriched, _prov_compact, priced_cnt, _j_hits = _enrich_search_results(
            http,
            results,
            provider,
            query,
            provider_state=provider_state,
            state=state,
            cfg=cfg_d,
            search_meta=s_meta,
            target_indep=min_mkt,
            allow_tinyfetch=True,
        )
        new_indep, new_hist, new_amz = classify_evidence_domains(prov_enriched)
        log.info(
            "Reforço 2.ª auditoria [%s] '%s' -> %d resultado(s) (%d com preço, %d indep., %d hist.)%s",
            provider,
            query,
            len(prov_enriched),
            priced_cnt,
            new_indep,
            new_hist,
            f" [{badge}]" if badge else "",
        )
        if priced_cnt == 0:
            return False

        extra_compact = _format_compact_evidence(prov_enriched, f"Q2 (reforço) [{provider}]: {query}")
        existing_compact = str(cand.get("compact_evidence") or "").strip()
        if existing_compact:
            existing_lines = set(existing_compact.splitlines())
            new_lines = [ln for ln in extra_compact.splitlines() if ln not in existing_lines]
            if new_lines:
                cand["compact_evidence"] = f"{existing_compact}\n" + "\n".join(new_lines)
                cand["compact_evidence"] = cand["compact_evidence"][:3800]
        else:
            cand["compact_evidence"] = extra_compact[:3800]

        # Update independent/history counters conservatively using unique domains across links + new results
        old_links = get_store_links(s_meta, max_links=5)
        new_links = extract_store_links(
            prov_enriched, is_amazon_deal=is_amz_deal, max_links=5, query_hint=query
        )
        merged_links: list[dict] = []
        seen_urls: set[str] = set()
        for item in old_links + new_links:
            u = item["url"]
            if u not in seen_urls:
                seen_urls.add(u)
                merged_links.append(item)
        s_meta["store_links"] = merged_links[:5]

        # Count unique independent domains across old store_links (non-history) and new enriched results
        old_indep_doms = {
            urlparse(it["url"]).netloc.lower().removeprefix("www.")
            for it in old_links
            if is_independent_retailer_domain(it["url"])
        }
        new_indep_doms = {
            urlparse(str(r.get("href") or "")).netloc.lower().removeprefix("www.")
            for r in prov_enriched
            if (r.get("page_price") or r.get("has_text_price"))
            and is_independent_retailer_domain(str(r.get("href") or ""))
        }
        s_meta["independent_priced_domains"] = max(
            indep_now,
            new_indep,
            len(old_indep_doms | new_indep_doms),
        )
        if new_hist > 0:
            s_meta["history_priced_domains"] = max(int(s_meta.get("history_priced_domains", 0) or 0), new_hist)
            s_meta["has_amazon_history"] = True
        if new_amz > 0:
            s_meta["amazon_priced_domains"] = max(int(s_meta.get("amazon_priced_domains", 0) or 0), new_amz)
        return True

    return False


def build_review_search_query(cand: dict) -> str:
    s1 = cand.get("stage1_verdict") or {}
    prod = str(s1.get("produto") or "").strip()
    if prod:
        cleaned = prod
        for _ in range(2):
            cleaned = REVIEW_QTY_SUFFIX_RE.sub("", cleaned).strip(" ,;-–—()")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        words = [w for w in cleaned.split() if w]
        if len(words) >= 2:
            core = " ".join(words[:8])
            return sanitize_search_query(f"{core} review pros cons problemas")

    post_text = str((cand.get("post") or {}).get("text") or "")
    primary_q, _ = build_search_queries(post_text)
    core = _clean_shopping_query(primary_q)
    if not core:
        return ""
    return sanitize_search_query(f"{' '.join(core.split()[:8])} review pros cons problemas")


def fetch_review_evidence(
    http: httpx.Client,
    cand: dict,
    provider_state: dict,
    state: dict | None,
    cfg: dict | None,
) -> str:
    if cand.get("review_fetched"):
        return str(cand.get("review_evidence") or "")

    cfg_d = cfg if isinstance(cfg, dict) else {}
    if not cfg_d.get("review_search_enabled", True):
        cand["review_fetched"] = True
        cand["review_evidence"] = ""
        return ""

    min_price = to_float(cfg_d.get("review_search_min_price_eur", 0), 0.0)
    promo_eur = to_float((cand.get("stage1_verdict") or {}).get("preco_promo_eur"), 0.0)
    if min_price > 0 and promo_eur > 0 and promo_eur < min_price:
        cand["review_fetched"] = True
        cand["review_evidence"] = ""
        return ""

    query = build_review_search_query(cand)
    if not query:
        cand["review_fetched"] = True
        cand["review_evidence"] = ""
        return ""

    raw_provs = cfg_d.get("review_search_providers")
    if isinstance(raw_provs, list) and raw_provs:
        providers = [
            str(p).strip().lower()
            for p in raw_provs
            if str(p).strip().lower() in ("tinysearch", "tavily", "exa", "ddgs")
        ]
    else:
        providers = ["tinysearch", "ddgs"]
    if not providers:
        providers = ["tinysearch", "ddgs"]

    exa_type = str(cfg_d.get("exa_search_type", "lite")).strip().lower()
    results: list[dict] = []
    used_provider = ""

    for provider in providers:
        p_state = provider_state.setdefault(provider, {"disabled": False})
        if p_state.get("disabled"):
            continue

        cap = get_search_provider_cap(provider, cfg_d)
        if cap > 0 and provider in ("tinysearch", "tavily", "exa"):
            t_cnt, _m_cnt = get_search_usage_counts(state, provider)
            if t_cnt >= cap:
                log.info(
                    "Pesquisa reviews [%s] no teto diário (%d/%d) — a avançar.",
                    provider,
                    t_cnt,
                    cap,
                )
                p_state["disabled"] = True
                continue

        if provider == "tinysearch":
            res, disable, err = search_tinysearch(
                http,
                query,
                location="",
                language="",
                purpose="Encontrar análises independentes, opiniões de utilizadores, defeitos crónicos, durabilidade e relação qualidade-preço deste produto e marca.",
                state=state,
                exclude_domains=TINYSEARCH_AGGREGATOR_DOMAINS,
            )
            if disable:
                p_state["disabled"] = True
        elif provider == "tavily":
            res, disable, err = search_tavily(http, query, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "exa":
            res, disable, err = search_exa(http, query, search_type=exa_type, state=state)
            if disable:
                p_state["disabled"] = True
        elif provider == "ddgs":
            res, err = search_ddgs(query)
        else:
            continue

        if err:
            continue

        usage_tag = ""
        badge = ""
        if provider in ("tinysearch", "tavily", "exa", "ddgs"):
            t_cnt, m_cnt = increment_search_usage(state, provider)
            badge = format_provider_usage_badge(provider, t_cnt, m_cnt, cap)
            if badge:
                usage_tag = f" [{badge}]"
        s_meta = cand.get("search_meta")
        if isinstance(s_meta, dict):
            if provider not in s_meta.setdefault("sources", []):
                s_meta["sources"].append(provider)
            if badge:
                s_meta.setdefault("source_usage", {})[provider] = badge

        filtered = []
        for r in res:
            href = str(r.get("href") or "")
            host = urlparse(href).netloc.lower() if _valid_http_url(href) else ""
            if host and is_deal_aggregator_host(host):
                continue
            filtered.append(r)

        log.info(
            "Pesquisa reviews [%s] '%s' -> %d resultado(s)%s",
            provider,
            query,
            len(filtered),
            usage_tag,
        )
        if filtered:
            results = filtered
            used_provider = provider
            break

    lines: list[str] = []
    if results:
        lines.append(f"Reviews [{used_provider}]: {query}")
        for r in results[:4]:
            href = str(r.get("href") or "")
            dom = urlparse(href).netloc.lower().removeprefix("www.") or "?"
            title = " ".join(str(r.get("title") or "").split())[:70]
            body = " ".join(str(r.get("body") or "").split())[:200]
            lines.append(f"- {dom} | {title} | {body}")

    compact_reviews = "\n".join(lines)[:900]
    cand["review_fetched"] = True
    cand["review_evidence"] = compact_reviews
    return compact_reviews


def normalize_quality_rating(raw_val) -> str:
    norm = normalize_text(str(raw_val or "")).strip()
    if norm in ("alto", "alta", "excelente", "bom", "boa"):
        return "alto"
    if norm in ("medio", "media", "razoavel"):
        return "medio"
    if norm in ("baixo", "baixa", "fraco", "fraca", "mau", "ma"):
        return "baixo"
    if norm in ("neutro", "neutra", "desconhecido", "sem dados", "indisponivel"):
        return "neutro"
    return ""


def passes_quality_gate(audited: dict, cfg: dict | None) -> bool:
    rating = normalize_quality_rating(audited.get("valor_compra"))
    if rating:
        audited["valor_compra"] = rating
    if not (cfg or {}).get("reject_low_quality_value", True):
        return True
    if rating == "baixo":
        audited["imperdivel"] = False
        nota = str(audited.get("nota_qualidade") or "").strip()
        just = str(audited.get("justificacao") or "").strip()
        tag = f"[Bloqueado Python: relação qualidade/preço baixa{f' — {nota}' if nota else ''}]"
        if "relação qualidade/preço baixa" not in just.lower():
            audited["justificacao"] = f"{just} {tag}".strip()
        return False
    return True


def format_quality_value_text(verdict: dict) -> str:
    rating = normalize_quality_rating(verdict.get("valor_compra"))
    nota = str(verdict.get("nota_qualidade") or "").strip()
    if not rating and not nota:
        return ""
    label_map = {
        "alto": "alta",
        "medio": "média",
        "baixo": "baixa",
        "neutro": "neutra",
    }
    label = label_map.get(rating, "")
    if label and nota:
        return f"{label} — {nota}"
    return label or nota


def format_evidence_for_model(
    enriched: list[dict],
    queries: list[str],
    gemma_mode: bool,
) -> str:
    max_chars = 2200 if gemma_mode else 4500
    header = f"Pesquisa executada: {queries[-1]}\n" if queries else ""
    lines: list[str] = []
    for r in enriched:
        body_text = extract_price_excerpt(r["body"], 220) if gemma_mode else r["body"][:500]
        if r.get("shopping_store") and r.get("page_price"):
            extra = f"\n  Google Shopping ({r['shopping_store']}): {r['page_price']}"
        elif r.get("page_price"):
            extra = f"\n  Preço extraído da página (JSON-LD/meta): {r['page_price']}"
        else:
            extra = ""
        lines.append(f"- {r['title']}\n  URL: {r['href']}\n  Resumo: {body_text}{extra}")
    return (header + "\n".join(lines))[:max_chars]


def to_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "sim", "yes")
    return False


def should_notify(verdict: dict, cfg: dict) -> bool:
    if not to_bool(verdict.get("imperdivel")):
        return False
    if str(verdict.get("confianca", "")).strip().lower() != "alta":
        return False

    promo = to_float(verdict.get("preco_promo_eur"))
    market = to_float(verdict.get("preco_mercado_habitual_eur"))
    if promo <= 0 or market <= promo:
        return False

    max_price = to_float(cfg.get("max_price_eur", 1500))
    if promo > max_price:
        return False

    savings = market - promo
    real_disc_pct = round((savings / market) * 100)
    verdict["poupanca_eur"] = round(savings, 2)
    verdict["desconto_real_pct"] = real_disc_pct

    min_disc = to_float(cfg.get("min_real_discount_pct", 30))
    hist_low_min_disc = to_float(cfg.get("hist_low_min_discount_pct", 20))
    is_hist_low = bool(verdict.get("minimo_historico_real"))

    return (real_disc_pct >= min_disc) or (is_hist_low and real_disc_pct >= hist_low_min_disc)


def is_super_deal(
    verdict: dict | None,
    cfg: dict | None = None,
    search_meta: dict | None = None,
) -> bool:
    """Classificação determinística Python do nível topo (🔥 IMPERDÍVEL) sobre ofertas já aprovadas."""
    if not isinstance(verdict, dict):
        return False
    if str(verdict.get("confianca", "")).strip().lower() != "alta":
        return False
    if normalize_quality_rating(verdict.get("valor_compra")) == "baixo":
        return False

    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    market = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    if promo <= 0 or market <= promo:
        return False

    cfg_d = cfg if isinstance(cfg, dict) else {}
    savings = round(market - promo, 2)
    real_disc_pct = round((savings / market) * 100)

    min_savings = max(0.0, to_float(cfg_d.get("super_deal_min_savings_eur", 0), 0.0))
    if min_savings > 0 and savings < min_savings:
        return False

    min_sources = max(1, int(cfg_d.get("super_deal_min_market_sources", 2) or 2))
    med_fontes = verdict.get("mediana_fontes")
    raw_prices = verdict.get("precos_mercado_encontrados")
    if isinstance(med_fontes, list) and med_fontes:
        sources_cnt = len(med_fontes)
    elif isinstance(raw_prices, list) and raw_prices:
        valid_stores = {
            normalize_store_name(str(it.get("loja", "")))
            for it in raw_prices
            if isinstance(it, dict)
            and not is_invalid_market_store_name(str(it.get("loja", "")))
            and 0 < to_float(it.get("preco_eur"), -1.0) < 50000
        }
        sources_cnt = len(valid_stores)
    else:
        sources_cnt = int((search_meta or {}).get("independent_priced_domains", 0) or 0)

    if sources_cnt < min_sources:
        return False

    min_disc = to_float(cfg_d.get("super_deal_min_discount_pct", 50), 50.0)
    hist_low_min_disc = to_float(cfg_d.get("super_deal_hist_low_min_discount_pct", 35), 35.0)
    is_hist_low = bool(verdict.get("minimo_historico_real"))

    return (real_disc_pct >= min_disc) or (is_hist_low and real_disc_pct >= hist_low_min_disc)


def is_amazon_history_store_name(store: str) -> bool:
    return any(w in store for w in AMAZON_HISTORY_STORE_WORDS)


def is_plain_amazon_store_name(store: str) -> bool:
    return bool(re.search(r"\bamazon\b", store)) and not is_amazon_history_store_name(store)


def is_invalid_market_store_name(store: str) -> bool:
    norm = normalize_store_name(store)
    if not norm:
        return True
    if any(w in norm for w in INVALID_STORE_WORDS):
        return True
    if any(w in norm for w in DEAL_AGGREGATOR_STORE_WORDS):
        return True
    if DEAL_AGGREGATOR_STORE_RE.search(norm):
        return True
    return False


def _strip_non_retailer_phrases(text_norm: str) -> str:
    cleaned = text_norm
    for phrase in DEAL_AGGREGATOR_STORE_WORDS + INVALID_STORE_WORDS:
        if phrase:
            cleaned = re.sub(rf"\b{re.escape(phrase)}\b", " ", cleaned)
    cleaned = DEAL_AGGREGATOR_STORE_RE.sub(" ", cleaned)
    return cleaned


def passes_amazon_reference_gate(audited: dict, cand: dict) -> bool:
    fontes_raw_pre = str(audited.get("fontes", "")).strip()
    if fontes_raw_pre:
        f_pre_norm = normalize_text(fontes_raw_pre)
        if any(w in f_pre_norm for w in DEAL_AGGREGATOR_STORE_WORDS) or DEAL_AGGREGATOR_STORE_RE.search(f_pre_norm):
            f_stripped = re.sub(r"\b\d+(?:[.,]\d+)?x?\b", " ", _strip_non_retailer_phrases(PRICE_RE.sub(" ", f_pre_norm)))
            leftover = [
                tok
                for tok in re.findall(r"[a-z0-9]+", f_stripped)
                if len(tok) >= 2 and tok not in FONTES_NOISE_WORDS and not is_amazon_history_store_name(tok)
            ]
            if not leftover:
                audited["imperdivel"] = False
                audited["confianca"] = "baixa"
                just = str(audited.get("justificacao", "")).strip()
                audited["justificacao"] = (
                    f"{just} [Bloqueado Python: referência exclusiva de blog/agregador de descontos, não de retalhista]"
                ).strip()
                return False

    is_amz_deal = bool(cand.get("is_amazon_deal")) or is_amazon_deal_context(
        str(cand.get("final_url", "")),
        cand.get("asin"),
        str((cand.get("post") or {}).get("text", "")),
    )
    if not is_amz_deal:
        return True

    search_meta = cand.get("search_meta") or {}
    has_hist = bool(search_meta.get("has_amazon_history"))
    indep_cnt = int(search_meta.get("independent_priced_domains", -1))

    fontes_raw = str(audited.get("fontes", "")).strip()
    fontes_norm = normalize_text(fontes_raw)
    mentions_hist = is_amazon_history_store_name(fontes_norm)
    mentions_amz = bool(re.search(r"\bamazon\b", fontes_norm))

    cleaned_fontes = PRICE_RE.sub(" ", fontes_norm)
    cleaned_fontes = _strip_non_retailer_phrases(cleaned_fontes)
    cleaned_fontes = re.sub(r"\b\d+(?:[.,]\d+)?x?\b", " ", cleaned_fontes)
    rem_tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", cleaned_fontes)
        if len(tok) >= 2 and tok not in FONTES_NOISE_WORDS and not is_amazon_history_store_name(tok)
    ]

    if mentions_hist and not has_hist and not rem_tokens:
        audited["imperdivel"] = False
        audited["confianca"] = "baixa"
        just = str(audited.get("justificacao", "")).strip()
        audited["justificacao"] = (
            f"{just} [Bloqueado Python: histórico de preço Amazon citado sem tracker verificado na evidência]"
        ).strip()
        return False

    if not rem_tokens and (mentions_amz or indep_cnt == 0):
        if not (has_hist and mentions_hist):
            audited["imperdivel"] = False
            audited["confianca"] = "baixa"
            just = str(audited.get("justificacao", "")).strip()
            audited["justificacao"] = (
                f"{just} [Bloqueado Python: Amazon é a única fonte sem histórico de preço verificado (CamelCamelCamel/Keepa)]"
            ).strip()
            return False

    return True


def reconcile_audited_verdict(audited: dict, cand: dict, cfg: dict) -> bool:
    """Recupera contradições óbvias da 2.ª auditoria (ex.: 4 retalhistas, -31%, justificação positiva, mas confianca='baixa')."""
    if not isinstance(audited, dict) or not isinstance(cand, dict):
        return False
    if normalize_quality_rating(audited.get("valor_compra")) == "baixo":
        return False
    if should_notify(audited, cfg):
        return False
    if (cand.get("stage1_verdict") or {}).get("watchlist_only"):
        return False

    just_text = str(audited.get("justificacao") or "").strip()
    if not just_text or REJECTION_JUSTIFICATION_RE.search(just_text):
        return False

    fontes_text = str(audited.get("fontes") or "").strip()
    if not fontes_text:
        return False

    search_meta = cand.get("search_meta") or {}
    indep_cnt = int(search_meta.get("independent_priced_domains", 0) or 0)
    has_hist = bool(search_meta.get("has_amazon_history"))
    strong_signal = bool(cand.get("strong_signal"))
    min_sources = (
        int(cfg.get("strong_signal_min_market_sources", 1))
        if strong_signal
        else int(cfg.get("min_market_sources", 2))
    )
    if indep_cnt < min_sources and not (has_hist and min_sources <= 1):
        return False

    probe = dict(audited)
    probe["imperdivel"] = True
    probe["confianca"] = "alta"
    if not should_notify(probe, cfg):
        return False
    if not passes_amazon_reference_gate(probe, cand):
        return False

    audited["imperdivel"] = True
    audited["confianca"] = "alta"
    audited["poupanca_eur"] = probe["poupanca_eur"]
    audited["desconto_real_pct"] = probe["desconto_real_pct"]
    audited["recovered_stage2_contradiction"] = True
    log.info(
        "[%s] Contradição recuperada na 2.ª auditoria (%d lojas indep., -%s%%): %s",
        cand.get("channel_name", "?"),
        indep_cnt,
        probe.get("desconto_real_pct", "?"),
        audited.get("produto", "?"),
    )
    return True


SINGLE_SOURCE_DISQUALIFY_RE = re.compile(
    r"\b(?:"
    r"marca\s+(?:gen[ée]rica|pr[óo]pria|desconhecida)|dropshipping|"
    r"modelo\s+diferente|vers[ãa]o\s+(?:diferente|superior|inferior)|produto\s+diferente|"
    r"pvpr\s+inflacionad|cup[ãa]o\s+falso|recondicionad|segunda\s+m[ãa]o|esgotad[oa]|"
    r"rela[çc][ãa]o\s+qualidade/pre[çc]o\s+baixa"
    r")\b",
    re.IGNORECASE,
)


def qualifies_single_source_private(
    verdict: dict | None,
    cfg: dict | None,
    is_amazon_deal: bool = False,
    evidence_has_amazon_history: bool = False,
    strong_signal: bool = False,
    stage1_verdict: dict | None = None,
    s2_used_vision: bool = False,
) -> bool:
    """Verifica se uma oferta rejeitada apenas por ter 1 fonte externa cumpre os critérios para revisão privada."""
    if not isinstance(verdict, dict) or not isinstance(cfg, dict):
        return False
    if not cfg.get("single_source_private_enabled", False):
        return False
    if strong_signal:
        return False
    if normalize_quality_rating(verdict.get("valor_compra")) == "baixo":
        return False

    just_text = str(verdict.get("justificacao") or "").strip()
    if just_text and SINGLE_SOURCE_DISQUALIFY_RE.search(just_text):
        return False

    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    max_price = to_float(cfg.get("max_price_eur", 1500), 1500.0)
    if promo <= 0 or promo > max_price:
        return False

    by_store = _extract_verified_external_market_prices(
        verdict,
        is_amazon_deal=is_amazon_deal,
        evidence_has_amazon_history=evidence_has_amazon_history,
    )
    if len(by_store) != 1:
        return False

    store_market = round(next(iter(by_store.values())), 2)
    s2_has_m90_key = "media_90d_eur" in verdict and verdict.get("media_90d_eur") is not None
    v_m90 = _extract_valid_media_90d(verdict.get("media_90d_eur"), promo)
    s1_m90 = _extract_valid_media_90d((stage1_verdict or {}).get("media_90d_eur"), promo)
    if v_m90 > 0:
        media_90d = v_m90
    elif s2_used_vision and s2_has_m90_key:
        media_90d = 0.0
    else:
        media_90d = s1_m90

    effective_market = store_market
    if cfg.get("media_90d_cap_enabled", True) and media_90d > 0 and media_90d < store_market:
        effective_market = media_90d
        verdict["media_90d_eur"] = media_90d
        verdict["media_90d_cap_applied"] = True
    else:
        verdict.pop("media_90d_cap_applied", None)

    if effective_market <= promo:
        return False

    savings = round(effective_market - promo, 2)
    real_disc_pct = round((savings / effective_market) * 100)
    min_ss_disc = to_float(cfg.get("single_source_private_min_discount_pct", 45), 45.0)
    if real_disc_pct < min_ss_disc:
        return False

    verdict["preco_mercado_habitual_eur"] = effective_market
    verdict["poupanca_eur"] = savings
    verdict["desconto_real_pct"] = real_disc_pct
    verdict["mediana_fontes"] = [f"{k}: {v:.2f} EUR" for k, v in by_store.items()]
    if not str(verdict.get("fontes") or "").strip():
        verdict["fontes"] = "; ".join(verdict["mediana_fontes"])
    verdict["single_source_private"] = True
    return True


def apply_median_gate(
    verdict: dict,
    cfg: dict,
    strong_signal: bool = False,
    allow_contradiction_recovery: bool = False,
    is_amazon_deal: bool = False,
    evidence_has_amazon_history: bool = False,
    watchlist_match: dict | None = None,
    allow_single_source_private: bool = False,
) -> bool:
    wl_target_max = to_float((watchlist_match or {}).get("max_price"), 0.0)
    if str(verdict.get("confianca", "")).lower() != "alta":
        if watchlist_match and wl_target_max > 0 and should_notify_watchlist(verdict, watchlist_match, cfg):
            verdict["watchlist_only"] = True
            return True
        if allow_single_source_private and qualifies_single_source_private(
            verdict,
            cfg,
            is_amazon_deal=is_amazon_deal,
            evidence_has_amazon_history=evidence_has_amazon_history,
            strong_signal=strong_signal,
        ):
            verdict["imperdivel"] = False
            verdict["confianca"] = "baixa"
            return True
        return False

    originally_imperdivel = bool(verdict.get("imperdivel"))
    if not originally_imperdivel:
        if watchlist_match and should_notify_watchlist(verdict, watchlist_match, cfg):
            verdict["watchlist_only"] = True
            return True
        if not allow_contradiction_recovery:
            return False
        just_text = str(verdict.get("justificacao", "")).strip()
        if REJECTION_JUSTIFICATION_RE.search(just_text):
            return False

    min_sources = (
        int(cfg.get("strong_signal_min_market_sources", 1))
        if strong_signal
        else int(cfg.get("min_market_sources", 2))
    )
    raw_prices = verdict.get("precos_mercado_encontrados")
    by_store: dict[str, float] = {}
    rejected_plain_amazon = False
    rejected_unverified_history = False

    if isinstance(raw_prices, list):
        for item in raw_prices:
            if not isinstance(item, dict):
                continue
            store = normalize_store_name(str(item.get("loja", "")))
            price = to_float(item.get("preco_eur"), -1.0)
            if is_invalid_market_store_name(store):
                continue
            if is_amazon_deal:
                if is_plain_amazon_store_name(store):
                    rejected_plain_amazon = True
                    continue
                if is_amazon_history_store_name(store) and not evidence_has_amazon_history:
                    rejected_unverified_history = True
                    continue
            if 0 < price < 50000:
                by_store[store] = min(by_store.get(store, price), price)

    if len(by_store) < min_sources:
        if watchlist_match and wl_target_max > 0 and should_notify_watchlist(verdict, watchlist_match, cfg):
            verdict["imperdivel"] = False
            verdict["watchlist_only"] = True
            return True
        if allow_single_source_private and qualifies_single_source_private(
            verdict,
            cfg,
            is_amazon_deal=is_amazon_deal,
            evidence_has_amazon_history=evidence_has_amazon_history,
            strong_signal=strong_signal,
        ):
            verdict["imperdivel"] = False
            verdict["confianca"] = "baixa"
            return True
        verdict["imperdivel"] = False
        verdict["confianca"] = "baixa"
        just = str(verdict.get("justificacao", "")).strip()
        if is_amazon_deal and len(by_store) == 0 and (rejected_plain_amazon or rejected_unverified_history):
            reason = (
                "[Bloqueado Python: Amazon é a única fonte sem histórico de preço verificado "
                "(CamelCamelCamel/Keepa/Savemoney)]"
            )
        else:
            reason = f"[Bloqueado Python: apenas {len(by_store)} fonte(s) externa(s) válida(s), mínimo {min_sources}]"
        if "[bloqueado python:" not in just.lower():
            verdict["justificacao"] = f"{just} {reason}".strip()
        return False

    median_market = round(statistics.median(by_store.values()), 2)
    promo = to_float(verdict.get("preco_promo_eur"))
    max_price = to_float(cfg.get("max_price_eur", 1500))
    media_90d = _extract_valid_media_90d(verdict.get("media_90d_eur"), promo)
    effective_market = median_market
    capped_by_90d = False
    if cfg.get("media_90d_cap_enabled", True) and media_90d > 0 and media_90d < median_market:
        effective_market = media_90d
        capped_by_90d = True
        verdict["media_90d_eur"] = media_90d
        verdict["media_90d_cap_applied"] = True
        verdict["mediana_lojas_eur"] = median_market
    else:
        verdict.pop("media_90d_cap_applied", None)

    verdict["preco_mercado_habitual_eur"] = effective_market
    verdict["mediana_fontes"] = [f"{k}: {v:.2f} EUR" for k, v in by_store.items()]
    if promo > 0 and effective_market > promo:
        verdict["poupanca_eur"] = round(effective_market - promo, 2)
        verdict["desconto_real_pct"] = round(((effective_market - promo) / effective_market) * 100)
    else:
        verdict["poupanca_eur"] = 0.0
        verdict["desconto_real_pct"] = 0

    def _median_block_reason() -> str:
        if promo > max_price:
            return f"[Bloqueado Python: preço {promo:.2f} EUR acima do máximo {max_price:.0f} EUR]"
        disc = round(((effective_market - promo) / effective_market) * 100) if effective_market > 0 else 0
        disc_txt = f"-{disc}%" if disc >= 0 else f"+{abs(disc)}%"
        if capped_by_90d:
            return f"[Bloqueado Python: teto média 90d {media_90d:.2f} EUR (lojas {median_market:.2f} EUR) -> {disc_txt}]"
        return f"[Bloqueado Python: mediana real {median_market:.2f} EUR -> {disc_txt}]"

    if not originally_imperdivel:
        probe = dict(verdict)
        probe["imperdivel"] = True
        probe["preco_mercado_habitual_eur"] = effective_market
        if not should_notify(probe, cfg):
            verdict["imperdivel"] = False
            just = str(verdict.get("justificacao", "")).strip()
            if "[bloqueado python:" not in just.lower():
                verdict["justificacao"] = f"{just} {_median_block_reason()}".strip()
            return False
        verdict["imperdivel"] = True
        verdict["recovered_from_contradiction"] = True
        verdict["poupanca_eur"] = probe["poupanca_eur"]
        verdict["desconto_real_pct"] = probe["desconto_real_pct"]
        just = str(verdict.get("justificacao", "")).strip()
        verdict["justificacao"] = (
            f"{just} [Recuperado Python: confiança alta com desconto real -{probe['desconto_real_pct']}% apesar de imperdivel=false -> enviado para 2.ª auditoria]"
        ).strip()
        return True

    if not should_notify(verdict, cfg):
        if watchlist_match and should_notify_watchlist(verdict, watchlist_match, cfg):
            verdict["imperdivel"] = False
            verdict["watchlist_only"] = True
            return True
        verdict["imperdivel"] = False
        just = str(verdict.get("justificacao", "")).strip()
        if "[bloqueado python:" not in just.lower():
            verdict["justificacao"] = f"{just} {_median_block_reason()}".strip()
        return False

    return True


def apply_stage2_median_gate(
    audited: dict,
    cand: dict,
    cfg: dict,
) -> bool:
    """Crivo determinístico Python na saída da 2.ª auditoria: filtra fontes inválidas/Amazon e recalcula a mediana."""
    if not isinstance(audited, dict) or not isinstance(cand, dict):
        return False

    strong_signal = bool(cand.get("strong_signal"))
    is_amz_deal = bool(cand.get("is_amazon_deal")) or is_amazon_deal_context(
        str(cand.get("final_url", "")),
        cand.get("asin"),
        str((cand.get("post") or {}).get("text", "")),
    )
    has_amz_hist = bool((cand.get("search_meta") or {}).get("has_amazon_history"))
    min_sources = (
        int(cfg.get("strong_signal_min_market_sources", 1))
        if strong_signal
        else int(cfg.get("min_market_sources", 2))
    )

    raw_prices = audited.get("precos_mercado_encontrados")
    by_store: dict[str, float] = {}
    rejected_plain_amazon = False
    rejected_unverified_history = False

    if isinstance(raw_prices, list):
        for item in raw_prices:
            if not isinstance(item, dict):
                continue
            store = normalize_store_name(str(item.get("loja", "")))
            price = to_float(item.get("preco_eur"), -1.0)
            if is_invalid_market_store_name(store):
                continue
            if is_amz_deal:
                if is_plain_amazon_store_name(store):
                    rejected_plain_amazon = True
                    continue
                if is_amazon_history_store_name(store) and not has_amz_hist:
                    rejected_unverified_history = True
                    continue
            if 0 < price < 50000:
                by_store[store] = min(by_store.get(store, price), price)

    if len(by_store) < min_sources:
        was_positive = to_bool(audited.get("imperdivel")) or (
            str(audited.get("confianca", "")).strip().lower() == "alta"
        )
        audited["imperdivel"] = False
        audited["confianca"] = "baixa"
        if was_positive:
            just = str(audited.get("justificacao", "")).strip()
            if is_amz_deal and len(by_store) == 0 and (rejected_plain_amazon or rejected_unverified_history):
                reason = (
                    "[Bloqueado Python (2.ª auditoria): Amazon é a única fonte sem histórico de preço verificado "
                    "(CamelCamelCamel/Keepa/Savemoney)]"
                )
            else:
                reason = (
                    f"[Bloqueado Python (2.ª auditoria): apenas {len(by_store)} fonte(s) externa(s) válida(s) "
                    f"em precos_mercado_encontrados, mínimo {min_sources}]"
                )
            if "[bloqueado python" not in just.lower():
                audited["justificacao"] = f"{just} {reason}".strip()
        return False

    median_market = round(statistics.median(by_store.values()), 2)
    promo = to_float(audited.get("preco_promo_eur"), 0.0)
    max_price = to_float(cfg.get("max_price_eur", 1500))

    s2_used_vision = bool(audited.pop("_stage2_used_vision", False))
    s2_has_m90_key = "media_90d_eur" in audited and audited.get("media_90d_eur") is not None
    s2_m90 = _extract_valid_media_90d(audited.get("media_90d_eur"), promo)
    s1_m90 = _extract_valid_media_90d((cand.get("stage1_verdict") or {}).get("media_90d_eur"), promo)
    if s2_m90 > 0:
        media_90d = s2_m90
    elif s2_used_vision and s2_has_m90_key:
        media_90d = 0.0
    else:
        media_90d = s1_m90

    effective_market = median_market
    capped_by_90d = False
    if cfg.get("media_90d_cap_enabled", True) and media_90d > 0 and media_90d < median_market:
        effective_market = media_90d
        capped_by_90d = True
        audited["media_90d_eur"] = media_90d
        audited["media_90d_cap_applied"] = True
        audited["mediana_lojas_eur"] = median_market
    else:
        audited.pop("media_90d_cap_applied", None)

    audited["preco_mercado_habitual_eur"] = effective_market
    audited["mediana_fontes"] = [f"{k}: {v:.2f} EUR" for k, v in by_store.items()]
    if not str(audited.get("fontes") or "").strip():
        audited["fontes"] = "; ".join(audited["mediana_fontes"])
    if capped_by_90d and "90d" not in normalize_text(str(audited.get("fontes") or "")) and "90 dias" not in normalize_text(str(audited.get("fontes") or "")):
        audited["fontes"] = f"{str(audited.get('fontes') or '').strip()} (teto média 90d: {media_90d:.2f} €)".strip()

    if promo > 0 and effective_market > promo:
        audited["poupanca_eur"] = round(effective_market - promo, 2)
        audited["desconto_real_pct"] = round(((effective_market - promo) / effective_market) * 100)
    else:
        audited["poupanca_eur"] = 0.0
        audited["desconto_real_pct"] = 0

    if to_bool(audited.get("imperdivel")) and not should_notify(audited, cfg):
        audited["imperdivel"] = False
        just = str(audited.get("justificacao", "")).strip()
        if promo > max_price:
            reason = f"[Bloqueado Python (2.ª auditoria): preço {promo:.2f} EUR acima do máximo {max_price:.0f} EUR]"
        else:
            disc = round(((effective_market - promo) / effective_market) * 100) if effective_market > 0 else 0
            disc_txt = f"-{disc}%" if disc >= 0 else f"+{abs(disc)}%"
            if capped_by_90d:
                reason = f"[Bloqueado Python (2.ª auditoria): teto média 90d {media_90d:.2f} EUR (lojas {median_market:.2f} EUR) -> {disc_txt}]"
            else:
                reason = f"[Bloqueado Python (2.ª auditoria): mediana real {median_market:.2f} EUR -> {disc_txt}]"
        if "[bloqueado python" not in just.lower():
            audited["justificacao"] = f"{just} {reason}".strip()
        return False

    return True


def evaluate_deal_single(
    client: genai.Client,
    model_name: str,
    channel_name: str,
    post: dict,
    image_bytes: bytes | None,
    final_url: str,
    asin: str | None,
    enriched_results: list[dict],
    search_meta: dict,
    cfg: dict,
    stage1_deadline: float,
    strong_signal: bool = False,
    is_amazon_brand: bool = False,
) -> tuple[dict, str]:
    min_disc = cfg.get("min_real_discount_pct", 30)
    hist_low_min_disc = cfg.get("hist_low_min_discount_pct", 20)
    max_price = cfg.get("max_price_eur", 1500)
    min_sources = (
        int(cfg.get("strong_signal_min_market_sources", 1))
        if strong_signal
        else int(cfg.get("min_market_sources", 2))
    )
    gemma_mode = is_gemma_model(model_name)
    evidence_text = format_evidence_for_model(
        enriched_results, search_meta.get("queries", []), gemma_mode
    )

    if strong_signal:
        brand_rule = (
            "   - EXCEÇÃO DE SINAL FORTE (post assinala erro/bug/mínimo): marcas próprias da Amazon "
            "(Amazon Basics/Essentials/Solimo) e marcas menos conhecidas/genéricas NÃO devem ser rejeitadas "
            "automaticamente apenas pela marca, MAS exige ceticismo máximo contra PVPR inflacionado ou cupões falsos.\n"
            f"   - Preenche `precos_mercado_encontrados` APENAS com preços reais presentes na \"Evidência de pesquisa web\" "
            f"(mínimo {min_sources} fonte externa válida: comparador/histórico de preço como CamelCamelCamel/Keepa, "
            "retalhista independente ou produto equivalente com especificações idênticas — assinala \"(histórico)\" "
            "ou \"(equivalente)\" em `loja` e `fontes`). Não inventes preços nem incluas o preço promocional da oferta."
        )
        conf_rule = (
            f"   - Define \"confianca\": \"alta\" APENAS se houver >= {min_sources} preço(s) real(is) verificável(is) "
            "na evidência acima (mesmo modelo, histórico real de preço ou equivalente com especificações iguais), "
            "normalizado(s) na mesma base de quantidade."
        )
        hist_rule = (
            "   - Define \"minimo_historico_real\": true APENAS se os dados provarem preço genuinamente abaixo do "
            "mínimo habitual de mercado (nunca baseado apenas no preço riscado do post)."
        )
    else:
        brand_rule = (
            "   - Rejeita marcas próprias da Amazon ou marcas genéricas/dropshipping sem presença comercial em retalhistas independentes.\n"
            f"   - Preenche `precos_mercado_encontrados` APENAS com preços reais efetivamente presentes na \"Evidência de pesquisa web\" "
            f"acima para o MESMO produto/modelo em lojas ou comparadores distintos (mínimo {min_sources} fontes independentes para aprovar). "
            "Não inventes preços nem incluas o preço promocional da oferta."
        )
        conf_rule = (
            f"   - Define \"confianca\": \"alta\" APENAS se houver >= {min_sources} preços reais independentes na evidência "
            "acima para o mesmo produto/modelo, normalizados na mesma base de quantidade."
        )
        hist_rule = (
            "   - Define \"minimo_historico_real\": true APENAS se os dados provarem preço abaixo do mínimo habitual numa marca reconhecida."
        )

    is_amz_deal = bool(search_meta.get("is_amazon_deal")) or is_amazon_deal_context(
        final_url, asin, post.get("text", "")
    )
    has_amz_hist = bool(search_meta.get("has_amazon_history"))
    indep_priced_cnt = int(search_meta.get("independent_priced_domains", 0) or 0)
    banner_parts = []
    if strong_signal:
        banner_parts.append(
            f"Sinal forte detetado no post (erro/bug/mínimo): SIM | Marca própria Amazon: {'SIM' if is_amazon_brand else 'NÃO'}"
        )
    if is_amz_deal:
        if indep_priced_cnt >= min_sources:
            banner_parts.append(
                f"Oferta Amazon: SIM | Retalhistas independentes com preço na evidência: {indep_priced_cnt} "
                "(histórico Amazon dispensável — compara diretamente contra os retalhistas independentes)"
            )
        else:
            banner_parts.append(
                f"Oferta Amazon: SIM | Retalhistas independentes na evidência: {indep_priced_cnt} | "
                f"Histórico de preço Amazon verificado na evidência: {'SIM' if has_amz_hist else 'NÃO'}"
            )
    signal_banner = ("\n".join(banner_parts) + "\n") if banner_parts else ""

    prompt = f"""Atua como analista de preços rigoroso e cético para o mercado português (Amazon.es e retalho em Portugal). A publicação pode estar em português ou espanhol; responde sempre em português de Portugal.

Publicação do canal {channel_name}:
{post['text']}

URL resolvido: {final_url}
ASIN Amazon.es (apenas referência interna): {asin or 'N/A'}
{signal_banner}
Evidência de pesquisa web (resultados externos):
{evidence_text}

Protocolo obrigatório de auditoria:
1. Produto, quantidade e preço promocional real (base de comparação uniforme):
   - Identifica marca, nome comercial, referência/modelo exato e a quantidade total exigida pela oferta (unidade, pack ou compra múltipla — ex.: "leve 2", "2.ª unidade a -50%", ml, g, cápsulas).
   - Define `preco_promo_eur` como o custo TOTAL real da compra exigida pela oferta (incluindo cupões, descontos diretos, Subscreva e Poupe / Compra recurrente ou soma das N unidades obrigatórias).
   - Portes de envio: assume envio gratuito em ofertas da Amazon (Prime) e retalhistas portugueses com levantamento em loja; SÓ deves somar portes a `preco_promo_eur` se o texto da publicação indicar explicitamente um custo de envio (ex.: "+ 3,99 € portes" ou "+ 4,95 € envío"), declarando-o em `condicoes`.
   - Ofertas com Subscreva e Poupe / Compra recurrente (cancelável após envio) e compras múltiplas são válidas, desde que o desconto real cumpra os critérios e a exigência fique explícita em `condicoes`.
2. Validação da marca e dos preços externos (`precos_mercado_encontrados`):
{brand_rule}
   - É PROIBIDO usar o PVPR/PVP/preço riscado do post, blogs/agregadores de promoções (Portugal Geek, Dezcontos, Chollometro, Ainanas, Boacena, Cupões Tá Fixe / sites de cupões) ou sites de reviews (DECO Proteste) como referência de mercado.
   - Se a imagem ou o texto do post mostrar uma "Média 90 dias" ou preço médio recente (ex.: gráfico do canal/Keepa/Camel), extrai esse valor normalizado para a mesma quantidade total em `media_90d_eur` (ou `0.0` se não existir — NUNCA coloques o PVPR riscado neste campo). Se for inferior às lojas externas, usa-o como teto máximo do preço habitual real (mas nunca como fonte única para aprovar sem evidência externa).
   - Se existir imagem anexada, resume em `notas_imagem` (1 frase curta e factual, máx. 160 car.) apenas detalhes visuais relevantes que complementem o texto (ex.: valor do gráfico de média 90 dias, quantidade/pack ou variante exata visível na foto); caso contrário deixa `""`.
   - REGRA AMAZON OBRIGATÓRIA: em ofertas da Amazon, é PROIBIDO usar o preço atual/base/habitual da própria Amazon (ex.: "Amazon.es") como referência em `precos_mercado_encontrados`. Se existirem >= {min_sources} retalhistas independentes válidos na evidência para o mesmo produto, aprova normalmente com base nesses retalhistas (NÃO exijas histórico Amazon nem reduzas `confianca` para `"baixa"` nesse caso). SÓ exijas histórico de preço verificado na evidência (CamelCamelCamel, Keepa, Savemoney ou Hagglezon) quando NÃO existirem retalhistas independentes suficientes — se faltarem ambos, define obrigatoriamente `confianca`: "baixa" e `imperdivel`: false.
   - Normalização obrigatória de quantidade: cada `preco_eur` em `precos_mercado_encontrados` TEM de corresponder exatamente à MESMA quantidade/volume total usada em `preco_promo_eur` (ex.: se a oferta obriga a comprar 2 unidades e a loja externa vende 1 unidade a 18 EUR, regista 36.0 EUR e indica "2x 18 EUR" em `fontes`).
   - Em consumíveis/perfumes/alimentação, valida o preço por unidade/litro/kg/dose face a formatos normais em Portugal.
3. Decisão final (critério estritamente percentual):
{conf_rule}
{hist_rule}
   - Define "imperdivel": true APENAS se o preço for <= {max_price} EUR e cumprir uma destas vias face à mediana dos preços encontrados:
     a) desconto real >= {min_disc}%;
     b) mínimo histórico genuíno E desconto real >= {hist_low_min_disc}%.
   - Coerência obrigatória: se existirem >= {min_sources} fontes externas válidas e o desconto calculado cumprir a via (a) ou (b) sem motivo de rejeição, define obrigatoriamente `"confianca": "alta"` e `"imperdivel": true`.

Responde APENAS com JSON válido (sem markdown nem texto fora do JSON):
{{
  "imperdivel": <true ou false>,
  "confianca": "alta | baixa",
  "minimo_historico_real": <true ou false>,
  "produto": "Marca, modelo exato e quantidade total (ex.: 2x ou Pack 100 un.)",
  "preco_promo_eur": 0.0,
  "preco_mercado_habitual_eur": 0.0,
  "precos_mercado_encontrados": [
    {{"loja": "Nome da loja ou comparador", "preco_eur": 0.0}}
  ],
  "poupanca_eur": 0.0,
  "desconto_real_pct": 0,
  "media_90d_eur": 0.0,
  "notas_imagem": "",
  "condicoes": "Nenhuma",
  "fontes": "Lojas/comparadores verificados e respetivos preços (indicar se multiplicados para igualar quantidade)",
  "justificacao": "1 a 2 frases diretas e objetivas com os números encontrados."
}}"""

    contents: list = [prompt]
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))

    for attempt in range(2):
        call_start = time.monotonic()
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.1),
            )
            verdict = parse_json_response((response.text or "").strip())
            if not verdict:
                return {"imperdivel": False}, "ok"
            s1_promo_v = to_float(verdict.get("preco_promo_eur"), 0.0)
            if not image_bytes and not MEDIA_90D_TEXT_RE.search(normalize_text(post.get("text", ""))):
                verdict["media_90d_eur"] = 0.0
            else:
                verdict["media_90d_eur"] = _extract_valid_media_90d(verdict.get("media_90d_eur"), s1_promo_v)
            if not image_bytes:
                verdict["notas_imagem"] = ""
            else:
                raw_img_note = " ".join(str(verdict.get("notas_imagem") or "").split()).strip()
                verdict["notas_imagem"] = truncate_utf16(raw_img_note, 160)
            return verdict, "ok"
        except genai_errors.APIError as exc:
            elapsed = time.monotonic() - call_start
            if exc.code in (401, 403):
                raise FatalAPIError(f"Erro autenticação API Gemini ({exc.code}): {exc}") from exc
            if exc.code in (400, 404):
                log.warning(
                    "Modelo %s rejeitado (%s) na Etapa 1 — a saltar no pool.",
                    model_name,
                    exc.code,
                )
                return {"err_bucket": "404" if exc.code == 404 else "err"}, "bad_model"
            if exc.code == 429 or "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                q_kind, q_wait_s, q_detail = classify_gemini_429(exc, cfg)
                if q_kind in ("rpd", "tpd"):
                    log.warning(
                        "Quota diária (%s) esgotada em %s — failover imediato e pausa até às 08:00. Detalhe API: %s",
                        q_kind.upper(),
                        model_name,
                        q_detail,
                    )
                    return {"quota_kind": q_kind, "wait_s": 0.0, "detail": q_detail}, "quota_blocked"
                if q_kind == "cooldown":
                    log.warning(
                        "Limite 429 prolongado em %s — pausa temporária de %d min (sem bloqueio diário). Detalhe API: %s",
                        model_name,
                        max(1, int(round(q_wait_s / 60))),
                        q_detail,
                    )
                    return {"quota_kind": "cooldown", "wait_s": q_wait_s, "detail": q_detail}, "quota_blocked"
                if attempt == 0:
                    retry_s = parse_retry_delay_seconds(str(exc))
                    wait_s = min(max(int(retry_s) + 2 if retry_s else 15, 5), 25)
                    if time.monotonic() + wait_s < stage1_deadline:
                        log.warning(
                            "Limite temporário RPM/TPM (429) em %s. Nova tentativa em %ds... Detalhe API: %s",
                            model_name,
                            wait_s,
                            q_detail,
                        )
                        time.sleep(wait_s)
                        continue
                log.warning(
                    "Limite temporário persistente (429) em %s — failover no pool. Detalhe API: %s",
                    model_name,
                    q_detail,
                )
                return {}, "rate_limited"
            if exc.code in (500, 502, 503, 504):
                if attempt == 0 and elapsed < 10.0 and (time.monotonic() + 8) < stage1_deadline:
                    log.warning(
                        "API Gemini indisponível (%s em %.1fs) em %s. Nova tentativa em 8s...",
                        exc.code,
                        elapsed,
                        model_name,
                    )
                    time.sleep(8)
                    continue
                log.warning(
                    "Modelo %s indisponível (%s após %.1fs) na Etapa 1 — failover imediato no pool.",
                    model_name,
                    exc.code,
                    elapsed,
                )
                return {"err_bucket": "5xx"}, "server_unavailable"
            log.error("Erro API Gemini (%s) em %s: %s", exc.code, model_name, exc)
            return {"imperdivel": False}, "other_error"
        except Exception as exc:
            elapsed = time.monotonic() - call_start
            if isinstance(exc, httpx.TimeoutException) or "timed out" in str(exc).lower():
                if attempt == 0 and elapsed < 10.0 and (time.monotonic() + 8) < stage1_deadline:
                    log.warning(
                        "Timeout rápido em %s (%.1fs). Nova tentativa em 8s...",
                        model_name,
                        elapsed,
                    )
                    time.sleep(8)
                    continue
                log.warning(
                    "Timeout em %s após %.1fs na Etapa 1 — failover imediato no pool.",
                    model_name,
                    elapsed,
                )
                return {"err_bucket": "to"}, "server_unavailable"
            log.error("Erro inesperado na avaliação (%s): %s", model_name, exc)
            return {"imperdivel": False}, "other_error"

    return {}, "server_unavailable"


def evaluate_deal_with_pool(
    client: genai.Client,
    stage1_models: list[str],
    state: dict,
    disabled_stage1: set[str],
    bad_stage1: set[str],
    channel_name: str,
    post: dict,
    image_bytes: bytes | None,
    final_url: str,
    asin: str | None,
    enriched_results: list[dict],
    search_meta: dict,
    cfg: dict,
    stage1_deadline: float,
    strong_signal: bool = False,
    is_amazon_brand: bool = False,
) -> tuple[dict, str]:
    exhausted = state.setdefault("exhausted_models", {})
    day_start_ts = get_gemini_day_start_ts()

    for model_name in stage1_models:
        if model_name in disabled_stage1:
            continue
        if is_model_blocked(exhausted, model_name):
            continue
        if time.monotonic() >= stage1_deadline:
            raise TimeBudgetReached("Limite de tempo da Etapa 1 atingido")

        verdict, err_kind = evaluate_deal_single(
            client,
            model_name,
            channel_name,
            post,
            image_bytes,
            final_url,
            asin,
            enriched_results,
            search_meta,
            cfg,
            stage1_deadline,
            strong_signal=strong_signal,
            is_amazon_brand=is_amazon_brand,
        )
        if err_kind in ("ok", "other_error"):
            s1_usage = state.setdefault("stage1_usage", {})
            if isinstance(s1_usage, dict):
                m_start = get_model_day_start_ts(model_name)
                ts_list = [t for t in s1_usage.get(model_name, []) if to_float(t, 0.0) >= m_start]
                ts_list.append(time.time())
                s1_usage[model_name] = ts_list
            return verdict, model_name

        err_bucket_hint = str(verdict.get("err_bucket") or "") if isinstance(verdict, dict) else ""
        record_model_error(
            state,
            model_name,
            err_bucket_hint or classify_model_error_bucket(err_kind),
            cfg=cfg,
        )
        if err_kind in ("daily_exhausted", "quota_blocked"):
            if isinstance(verdict, dict) and verdict.get("quota_kind"):
                record_model_quota_block(
                    state,
                    model_name,
                    str(verdict.get("quota_kind")),
                    wait_s=to_float(verdict.get("wait_s"), 0.0),
                    detail=str(verdict.get("detail") or ""),
                )
            else:
                record_model_quota_block(state, model_name, "rpd")
            disabled_stage1.add(model_name)
        elif err_kind == "bad_model":
            disabled_stage1.add(model_name)
            bad_stage1.add(model_name)
        else:
            disabled_stage1.add(model_name)

    if bad_stage1 and len(bad_stage1) >= len(stage1_models):
        raise FatalAPIError("Todos os modelos da Etapa 1 foram rejeitados (400/404).")
    raise RateLimitReached("Todos os modelos da Etapa 1 esgotados ou indisponíveis nesta execução")


def get_verifier_pools(cfg: dict) -> tuple[list[str], list[str], list[str]]:
    def _clean(key: str) -> list[str]:
        val = cfg.get(key)
        if isinstance(val, list):
            return [str(m).strip() for m in val if str(m).strip()]
        return []

    priority = _clean("priority_verifiers")
    standard = _clean("verifier_models")
    fallback = _clean("fallback_verifiers")
    if not (priority or standard or fallback):
        legacy = str(cfg.get("verifier_model", "")).strip()
        if legacy:
            standard = [legacy]
    return priority, standard, fallback


def is_priority_candidate(cand: dict, cfg: dict) -> bool:
    s1 = cand.get("stage1_verdict", {})
    if s1.get("single_source_private"):
        return False
    min_prio_disc = to_float(cfg.get("hydrogen_min_discount_pct", 45), 45.0)
    disc = to_float(s1.get("desconto_real_pct"), 0.0)
    sources_count = len(s1.get("mediana_fontes") or [])
    needs_strict_audit = bool(cand.get("strong_signal")) and (
        bool(cand.get("is_amazon_brand")) or sources_count < int(cfg.get("min_market_sources", 2))
    )
    return (
        bool(s1.get("minimo_historico_real"))
        or disc >= min_prio_disc
        or needs_strict_audit
        or bool(s1.get("recovered_from_contradiction"))
    )


def build_verifier_config(thinking_level: str) -> types.GenerateContentConfig:
    if thinking_level:
        try:
            return types.GenerateContentConfig(
                temperature=0.1,
                thinking_config=types.ThinkingConfig(thinking_level=thinking_level),
            )
        except Exception as exc:
            log.warning("thinking_config não suportado pelo SDK (%s) — a usar padrão.", exc)
    return types.GenerateContentConfig(temperature=0.1)


def _is_groq_daily_quota(resp_text: str, retry_after_hdr: str) -> bool:
    kind, _wait_s, _detail = classify_groq_429(resp_text, retry_after_hdr)
    return kind in ("rpd", "tpd")


def _post_json_with_wall_timeout(
    http: httpx.Client,
    endpoint: str,
    headers: dict,
    payload: dict,
    total_timeout_s: float,
) -> tuple[int, dict[str, str], str]:
    """Faz POST JSON com limite absoluto de tempo (wall-clock), bloqueando keep-alive infinitos."""
    req_start = time.monotonic()
    eff_total = max(5.0, float(total_timeout_s))
    req_deadline = req_start + eff_total
    try:
        req_timeout = httpx.Timeout(
            connect=min(10.0, eff_total),
            read=eff_total,
            write=min(10.0, eff_total),
            pool=min(10.0, eff_total),
        )
    except Exception:
        req_timeout = eff_total

    max_bytes = 2 * 1024 * 1024
    with http.stream("POST", endpoint, headers=headers, json=payload, timeout=req_timeout) as resp:
        status_code = int(resp.status_code)
        resp_headers = {str(k).lower(): str(v) for k, v in (resp.headers or {}).items()}
        chunks: list[bytes] = []
        total_len = 0
        for chunk in resp.iter_bytes():
            if time.monotonic() > req_deadline:
                elapsed = time.monotonic() - req_start
                raise TimeoutError(
                    f"Limite absoluto de {eff_total:.0f}s excedido durante leitura ({elapsed:.1f}s)"
                )
            if chunk:
                chunks.append(chunk)
                total_len += len(chunk)
                if total_len > max_bytes:
                    break
        if time.monotonic() > req_deadline:
            elapsed = time.monotonic() - req_start
            raise TimeoutError(f"Limite absoluto de {eff_total:.0f}s excedido ({elapsed:.1f}s)")
        body_text = b"".join(chunks).decode("utf-8", errors="replace")
        return status_code, resp_headers, body_text


def _call_openai_compat_verifier_text(
    http: httpx.Client,
    prompt: str,
    verifier_model: str,
    thinking_level: str,
    state: dict | None = None,
    cfg: dict | None = None,
    deadline: float | None = None,
    images: list[tuple[str, bytes]] | None = None,
    vision_meta: dict | None = None,
) -> tuple[str, str, str]:
    prov = get_external_llm_provider(verifier_model)
    if not prov or prov not in EXTERNAL_LLM_PROVIDERS:
        return "", f"Fornecedor externo desconhecido ({verifier_model})", "bad_model"

    meta = EXTERNAL_LLM_PROVIDERS[prov]
    prov_label = meta["label"]
    api_key = get_external_llm_api_key(prov)
    if not api_key:
        return "", f"{meta['env_name']} em falta ({verifier_model})", "bad_model"

    timeout_s = float((cfg or {}).get(f"{prov}_timeout_seconds", meta["timeout"]) or meta["timeout"])
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 8.0:
            return "", f"Limite de tempo da execução atingido ({verifier_model})", "time_budget"
        timeout_s = min(timeout_s, max(8.0, rem - 2.0))

    raw_model = strip_external_llm_prefix(verifier_model)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if prov in ("openrouter", "requesty"):
        headers["HTTP-Referer"] = "https://github.com/monitor-ofertas"
        headers["X-Title"] = "Monitor Ofertas"

    sys_msg = {
        "role": "system",
        "content": (
            "Atuas como auditor de preços cético para Portugal. "
            "Responde exclusivamente com JSON válido, sem markdown nem texto fora do JSON."
        ),
    }
    valid_images = [
        (pid, img_b)
        for pid, img_b in (images or [])
        if isinstance(img_b, (bytes, bytearray)) and 0 < len(img_b) <= 4 * 1024 * 1024
    ]
    used_vision = bool(valid_images)

    text_base_payload: dict = {
        "model": raw_model,
        "messages": [sys_msg, {"role": "user", "content": prompt}],
        "temperature": 0.1,
    }
    if used_vision:
        mm_parts: list[dict] = [{"type": "text", "text": prompt}]
        for pid, img_b in valid_images:
            mime = _detect_image_mime(bytes(img_b))
            b64_data = base64.b64encode(bytes(img_b)).decode("ascii")
            mm_parts.append({"type": "text", "text": f"Imagem da publicação do candidato id='{pid}':"})
            mm_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64_data}"}})
        base_payload: dict = {
            "model": raw_model,
            "messages": [sys_msg, {"role": "user", "content": mm_parts}],
            "temperature": 0.1,
        }
    else:
        base_payload = text_base_payload

    extra_opts: dict = {"response_format": {"type": "json_object"}}
    raw_low = raw_model.lower()
    if prov in ("groq", "sambanova") and "gpt-oss" in raw_low and thinking_level.lower() in ("low", "medium", "high"):
        extra_opts["reasoning_effort"] = thinking_level.lower()
    elif prov == "openrouter" and thinking_level.lower() in ("low", "medium", "high"):
        extra_opts["reasoning"] = {"effort": thinking_level.lower()}
    elif prov == "nvidia":
        if any(tok in raw_low for tok in ("kimi-k3", "inkling-2")):
            effort = thinking_level.lower() if thinking_level.lower() in ("low", "medium", "high") else "low"
            extra_opts["reasoning_effort"] = effort
        elif not bool((cfg or {}).get("nvidia_enable_thinking", False)):
            extra_opts["chat_template_kwargs"] = {"enable_thinking": False}

    payload = {**base_payload, **extra_opts}

    endpoint = meta["endpoint"]

    try:
        if used_vision:
            log.info(
                "A executar pedido via %s com %s (%d imagem(ns))...",
                prov_label,
                raw_model,
                len(valid_images),
            )
        else:
            log.info(
                "A executar pedido via %s com %s...",
                prov_label,
                raw_model,
            )
        status_code, resp_headers, resp_text = _post_json_with_wall_timeout(
            http,
            endpoint,
            headers=headers,
            payload=payload,
            total_timeout_s=timeout_s,
        )
        if status_code in (400, 413, 422) or (used_vision and status_code in (500, 502, 503)):
            resp_low = resp_text.lower()
            vision_err_tokens = (
                "image",
                "vision",
                "multimodal",
                "media",
                "base64",
                "too large",
                "payload",
                "content must be a string",
                "expected string",
            )
            vision_rejected = used_vision and (
                status_code in (413, 422, 500, 502, 503) or any(tok in resp_low for tok in vision_err_tokens)
            )
            if used_vision and not vision_rejected and status_code == 400:
                retry_to = timeout_s
                if deadline is not None:
                    rem_retry = deadline - time.monotonic()
                    if rem_retry < 8.0:
                        return "", f"Limite de tempo da execução atingido ({verifier_model})", "time_budget"
                    retry_to = min(timeout_s, max(8.0, rem_retry - 2.0))
                log.warning(
                    "%s devolveu 400 em %s (%s) — a repetir com imagem sem response_format/kwargs extra.",
                    prov_label,
                    raw_model,
                    resp_text[:160],
                )
                status_code, resp_headers, resp_text = _post_json_with_wall_timeout(
                    http,
                    endpoint,
                    headers=headers,
                    payload=base_payload,
                    total_timeout_s=retry_to,
                )
                if status_code in (400, 413, 422):
                    vision_rejected = True

            if vision_rejected or (not used_vision and status_code == 400):
                retry_to = timeout_s
                if deadline is not None:
                    rem_retry = deadline - time.monotonic()
                    if rem_retry < 8.0:
                        return "", f"Limite de tempo da execução atingido ({verifier_model})", "time_budget"
                    retry_to = min(timeout_s, max(8.0, rem_retry - 2.0))
                if used_vision:
                    log.warning(
                        "%s rejeitou pedido multimodal (%d) em %s (%s) — a repetir apenas em texto.",
                        prov_label,
                        status_code,
                        raw_model,
                        resp_text[:160],
                    )
                    used_vision = False
                    retry_payload = (
                        {**text_base_payload, **extra_opts}
                        if status_code != 400
                        else dict(text_base_payload)
                    )
                    if (
                        prov == "nvidia"
                        and "chat_template_kwargs" in extra_opts
                        and "chat_template_kwargs" not in retry_payload
                    ):
                        retry_payload["chat_template_kwargs"] = extra_opts["chat_template_kwargs"]
                else:
                    log.warning(
                        "%s devolveu 400 em %s (%s) — a repetir sem response_format/reasoning_effort.",
                        prov_label,
                        raw_model,
                        resp_text[:160],
                    )
                    retry_payload = text_base_payload
                status_code, resp_headers, resp_text = _post_json_with_wall_timeout(
                    http,
                    endpoint,
                    headers=headers,
                    payload=retry_payload,
                    total_timeout_s=retry_to,
                )

        if status_code in (401, 403):
            log.warning(
                "%s rejeitou autenticação (%d) em %s — verifica %s nos secrets.",
                prov_label,
                status_code,
                raw_model,
                meta["env_name"],
            )
            return "", f"Erro autenticação {prov_label} {status_code} ({verifier_model})", "bad_model"
        if status_code == 402:
            detail = _compact_api_error_detail(resp_text)
            log.warning(
                "%s devolveu 402 (sem saldo/créditos) em %s — a pausar hoje e saltar no pool. Detalhe API: %s",
                prov_label,
                raw_model,
                detail,
            )
            if state is not None:
                record_model_quota_block(state, verifier_model, "daily", detail=detail)
            return "", f"Sem saldo {prov_label} 402 ({verifier_model})", "bad_model"
        if status_code in (400, 404):
            log.warning(
                "Modelo %s %s rejeitado (%d: %s) — a saltar no pool.",
                prov_label,
                raw_model,
                status_code,
                resp_text[:160],
            )
            return "", f"Erro {status_code} ({verifier_model})", "bad_model"
        if status_code == 429:
            retry_after = str(resp_headers.get("retry-after", "")).strip()
            q_kind, q_wait_s, q_detail = classify_openai_compat_429(resp_text, retry_after, cfg)
            if q_kind in ("rpd", "tpd"):
                log.warning(
                    "Quota diária (%s) esgotada em %s (%s) — failover imediato. Detalhe API: %s",
                    q_kind.upper(),
                    prov_label,
                    raw_model,
                    q_detail,
                )
                if state is not None:
                    record_model_quota_block(state, verifier_model, q_kind, detail=q_detail)
                    if prov == "openrouter" and "free-models-per-day" in resp_text.lower():
                        record_model_quota_block(state, "openrouter:*", "rpd", detail=q_detail)
                    elif prov in ("mistral", "requesty"):
                        record_model_quota_block(state, f"{prov}:*", q_kind, detail=q_detail)
                return "", f"Quota diária {q_kind.upper()} esgotada ({verifier_model})", "quota_blocked"
            if q_kind == "cooldown":
                log.warning(
                    "Limite 429 prolongado em %s (%s) — pausa temporária de %d min (retry-after=%s). Detalhe API: %s",
                    prov_label,
                    raw_model,
                    max(1, int(round(q_wait_s / 60))),
                    retry_after or "-",
                    q_detail,
                )
                if state is not None:
                    record_model_quota_block(state, verifier_model, "cooldown", wait_s=q_wait_s, detail=q_detail)
                return "", f"Pausa temporária 429 ({verifier_model})", "quota_blocked"
            log.warning(
                "%s com limite temporário 429 em %s — failover imediato. Detalhe API: %s",
                prov_label,
                raw_model,
                q_detail,
            )
            return "", f"Indisponível 429 ({verifier_model})", "transient"
        if status_code in (500, 502, 503, 504):
            log.warning(
                "%s indisponível (%d) em %s — failover imediato (sem descontar quota local).",
                prov_label,
                status_code,
                raw_model,
            )
            return "", f"Indisponível {status_code} ({verifier_model})", "server_unavailable"
        if status_code >= 400:
            log.warning(
                "%s devolveu erro HTTP %d em %s (%s) — failover imediato.",
                prov_label,
                status_code,
                raw_model,
                resp_text[:160],
            )
            return "", f"Erro HTTP {status_code} ({verifier_model})", "server_unavailable"

        if not resp_text.strip():
            log.warning("%s devolveu corpo vazio em %s — failover imediato.", prov_label, raw_model)
            return "", f"Resposta vazia ({verifier_model})", "invalid_output"

        try:
            data = json.loads(resp_text)
        except json.JSONDecodeError:
            log.warning(
                "%s devolveu resposta não-JSON em %s (%s) — failover imediato.",
                prov_label,
                raw_model,
                resp_text[:160],
            )
            return "", f"Resposta inválida ({verifier_model})", "invalid_output"

        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
            if not content and msg.get("reasoning_content"):
                content = str(msg.get("reasoning_content") or "").strip()
        if not content:
            log.warning("%s devolveu conteúdo vazio em %s — failover imediato.", prov_label, raw_model)
            return "", f"Conteúdo vazio ({verifier_model})", "invalid_output"
        if isinstance(vision_meta, dict):
            vision_meta["used_vision"] = used_vision
        return content, "", "ok"
    except Exception as exc:
        log.warning("Timeout/erro em %s (%s: %s) — failover imediato.", prov_label, raw_model, exc)
        return "", f"Timeout/erro ({verifier_model})", "server_unavailable"


def _call_groq_verifier_text(
    http: httpx.Client,
    prompt: str,
    verifier_model: str,
    thinking_level: str,
    state: dict | None = None,
    cfg: dict | None = None,
) -> tuple[str, str, str]:
    return _call_openai_compat_verifier_text(
        http, prompt, verifier_model, thinking_level, state=state, cfg=cfg
    )


def verify_deals_batch_single(
    client: genai.Client,
    http: httpx.Client,
    batch: list[dict],
    verifier_model: str,
    cfg: dict,
    state: dict | None = None,
    deadline: float | None = None,
    image_cache: dict[str, bytes] | None = None,
    track_metrics: bool = True,
) -> tuple[dict[str, dict], str, str]:
    min_disc = cfg.get("min_real_discount_pct", 30)
    hist_low_min_disc = cfg.get("hist_low_min_discount_pct", 20)
    max_price = cfg.get("max_price_eur", 1500)
    raw_thinking = str(cfg.get("verifier_thinking_level", "LOW")).strip().upper()
    thinking_level = "" if is_gemma_model(verifier_model) else raw_thinking

    min_mkt_sources = int(cfg.get("min_market_sources", 2))
    payload_items = []
    for cand in batch:
        s1 = cand["stage1_verdict"]
        s_meta = cand.get("search_meta") or {}
        indep_cnt = int(s_meta.get("independent_priced_domains", 0) or 0)
        has_hist = bool(s_meta.get("has_amazon_history"))
        is_amz = bool(cand.get("is_amazon_deal") or cand.get("asin"))
        item_payload: dict = {
            "id": cand["post"]["id"],
            "canal": cand["channel_name"],
            "url": cand["final_url"],
            "sinal_forte": bool(cand.get("strong_signal")),
            "marca_amazon": bool(cand.get("is_amazon_brand")),
            "oferta_amazon": is_amz,
            "retalhistas_independentes_na_evidencia": indep_cnt,
            "texto_post": cand["post"]["text"][:800],
            "etapa_1": {
                "produto": s1.get("produto"),
                "preco_promo_eur": s1.get("preco_promo_eur"),
                "condicoes": s1.get("condicoes"),
                **(
                    {"media_90d_eur": _extract_valid_media_90d(s1.get("media_90d_eur"), to_float(s1.get("preco_promo_eur"), 0.0))}
                    if _extract_valid_media_90d(s1.get("media_90d_eur"), to_float(s1.get("preco_promo_eur"), 0.0)) > 0
                    else {}
                ),
                **(
                    {"notas_imagem": truncate_utf16(str(s1.get("notas_imagem") or "").strip(), 160)}
                    if str(s1.get("notas_imagem") or "").strip()
                    else {}
                ),
            },
            "evidencia_pesquisa": cand["compact_evidence"][:3800],
            "evidencia_reviews": str(cand.get("review_evidence") or "Sem reviews externas encontradas.")[:900],
            "historico_canais_90d": str(cand.get("channel_history_summary") or "Sem registos anteriores nos canais."),
        }
        if is_amz and (indep_cnt < min_mkt_sources or has_hist):
            item_payload["historico_amazon_na_evidencia"] = has_hist
        if isinstance(cand.get("amazon_eu_offer"), dict) and cand.get("amazon_eu_rescued"):
            item_payload["amazon_eu_resgatada"] = cand["amazon_eu_offer"]
        payload_items.append(item_payload)

    prompt = f"""Atuas como auditor sénior e cético (2.ª verificação independente em lote). Avalia de raiz CADA oferta da lista abaixo, sem assumir que a identificação da Etapa 1 está correta: confirma tanto a solidez factual do desconto como a relação qualidade/preço real da marca e do produto ao preço promocional final. Responde sempre em português de Portugal.

Candidatos a auditar (JSON):
{json.dumps(payload_items, ensure_ascii=False, indent=2)}

Regras obrigatórias para CADA candidato (critério estritamente percentual, sem mínimo em euros):
1. Preço promocional real e imagem: confirma `preco_promo_eur` em `texto_post`, nas imagens anexadas (quando existirem) e em `etapa_1.notas_imagem` para a quantidade TOTAL exigida (incluindo cupões, compra múltipla ou Subscreva e Poupe / Compra recurrente). Se as imagens anexadas ou `etapa_1.media_90d_eur` mostrarem uma "Média 90 dias" inferior às lojas externas, regista esse valor normalizado em `media_90d_eur` (ou `0.0` se não houver gráfico/média ou se a imagem anexada desmentir a Etapa 1 — nunca uses PVPR riscado) e usa-o como teto máximo do preço habitual real. EXCEÇÃO AMAZON EU: se existir `amazon_eu_resgatada` no JSON do candidato, valida `preco_promo_eur` contra `est_total_eur` dessa oferta verificada noutra loja Amazon europeia (já com acerto IVA 23% e portes) em vez do preço de `texto_post`, mantendo essa condição explícita em `condicoes`. Nos restantes casos, assume envio gratuito em Amazon Prime e retalhistas PT; SÓ soma portes se o texto indicar explicitamente um custo de envio.
2. Extração independente de `precos_mercado_encontrados` (obrigatório — o Python vai recalcular a mediana a partir desta lista): preenche `precos_mercado_encontrados` APENAS com preços reais efetivamente presentes em `evidencia_pesquisa` de RETALHISTAS ou COMPARADORES INDEPENDENTES para o MESMO produto/modelo/variante (REJEITA imediatamente referências de PVPR, blogs/agregadores de promoções como Portugal Geek, Dezcontos, Chollometro, Ainanas, Boacena, Cupões Tá Fixe ou sites de cupões, ou sites de reviews como DECO Proteste). Normaliza obrigatoriamente cada `preco_eur` para a MESMA quantidade/volume total de `preco_promo_eur` (ex.: se a oferta é para 2 unidades e a loja vende 1 unidade a 18 EUR, regista 36.0 EUR e indica "2x 18 EUR" em `fontes`; rejeita se a evidência for de versão superior, variante diferente ou outra marca). Nunca incluas o preço promocional da oferta nesta lista.
3. REGRA AMAZON E MARCAS: se `oferta_amazon` for true, é PROIBIDO incluir o preço atual/base da própria Amazon (ex.: "Amazon.es") em `precos_mercado_encontrados` ou aprovar usando apenas a Amazon como referência. Contudo, se existirem >= {min_mkt_sources} retalhistas independentes válidos na `evidencia_pesquisa` para o mesmo produto/modelo, o histórico de preço Amazon é DISPENSÁVEL — NÃO reduzas `confianca` para `"baixa"` pela ausência de CamelCamelCamel/Keepa. SÓ exijas histórico de preço verificado na evidência (`historico_amazon_na_evidencia: true`) quando não existirem retalhistas independentes suficientes; se faltarem ambos, rejeita com `confianca: "baixa"`. Se `sinal_forte` for false, rejeita marcas próprias da Amazon ou marcas genéricas/dropshipping sem >= {min_mkt_sources} fontes independentes fiáveis; se `sinal_forte` for true, exige máximo ceticismo contra PVPR inflacionado, cupões falsos ou preços normais de mercado. Nota: `historico_canais_90d` serve apenas como contexto de recorrência promocional nos canais (NUNCA o uses como preço habitual de mercado nem em substituição de retalhistas independentes ou histórico Amazon).
4. Relação qualidade/preço (objetiva, sem preferências pessoais — não rejeites por ser nicho ou produto infantil): avalia a marca e o modelo ao `preco_promo_eur` final com base em `evidencia_reviews` e conhecimento técnico verificado, segundo 4 critérios:
   a) Reputação real da marca na categoria (marca técnica/especialista vs. marca de moda a licenciar relógios/eletrónica ou marca genérica fraca).
   b) Obsolescência ou especificações claramente ultrapassadas para o preço promocional final.
   c) Problemas crónicos ou defeitos recorrentes documentados no modelo/gama.
   d) Alternativas claramente superiores pelo mesmo preço promocional (mesmo que o desconto percentual pareça alto).
   - Define `valor_compra` como `"alto"`, `"medio"`, `"baixo"` ou `"neutro"` (regra de abstinência: se não houver reviews conclusivas nem conhecimento seguro da referência, usa `"neutro"` sem inventar defeitos nem elogios).
   - Preenche `nota_qualidade` com 1 frase curta e factual (máx. 140 caracteres) sobre a marca/modelo e qualidade/preço.
   - Se `valor_compra` for `"baixo"` (ex.: fashion watch caro mesmo com desconto, modelo obsoleto ou defeito crónico grave), define obrigatoriamente `"imperdivel": false` e explica porquê em `justificacao`.
5. Decisão final e coerência obrigatória:
   - Define obrigatoriamente `"imperdivel": true` e `"confianca": "alta"` sempre que `valor_compra` não for `"baixo"`, o preço for <= {max_price} EUR, existirem fontes externas válidas em `precos_mercado_encontrados` e cumprir uma destas vias face à mediana real validada na mesma base de quantidade:
     a) desconto real >= {min_disc}%;
     b) mínimo histórico comprovado E desconto real >= {hist_low_min_disc}%.
   - Caso contrário, define `"imperdivel": false` (usa `"confianca": "baixa"` apenas quando faltarem fontes fiáveis ou houver dúvida no modelo/quantidade). Nunca aproves o desconto na `justificacao` deixando `"confianca": "baixa"` ou `"imperdivel": false`.

Responde APENAS com JSON válido contendo TODOS os IDs enviados:
{{
  "avaliacoes": [
    {{
      "id": "ID exato do candidato",
      "imperdivel": <true ou false>,
      "confianca": "alta | baixa",
      "minimo_historico_real": <true ou false>,
      "valor_compra": "alto | medio | baixo | neutro",
      "nota_qualidade": "1 frase curta e objetiva sobre qualidade/preço da marca e modelo.",
      "produto": "Marca, modelo exato e quantidade total",
      "preco_promo_eur": 0.0,
      "preco_mercado_habitual_eur": 0.0,
      "media_90d_eur": 0.0,
      "precos_mercado_encontrados": [
        {{"loja": "Nome da loja ou comparador", "preco_eur": 0.0}}
      ],
      "poupanca_eur": 0.0,
      "desconto_real_pct": 0,
      "condicoes": "Nenhuma",
      "fontes": "Lojas/comparadores verificados e respetivos preços na mesma base",
      "justificacao": "1 a 2 frases diretas e objetivas com os números validados."
    }}
  ]
}}"""

    if is_external_llm_model(verifier_model):
        ext_images: list[tuple[str, bytes]] = []
        if is_external_vision_model(verifier_model, cfg):
            for cand in batch:
                pid = str((cand.get("post") or {}).get("id") or "").strip()
                img_bytes = image_cache.get(pid) if isinstance(image_cache, dict) and pid else None
                if img_bytes is None:
                    img_url = (cand.get("post") or {}).get("image_url")
                    if img_url:
                        img_bytes = fetch_image_bytes(http, img_url)
                        if img_bytes and isinstance(image_cache, dict) and pid:
                            image_cache[pid] = img_bytes
                if img_bytes:
                    ext_images.append((pid, img_bytes))

        v_meta: dict = {"used_vision": False}
        raw_text, ext_status, ext_err = _call_openai_compat_verifier_text(
            http,
            prompt,
            verifier_model,
            raw_thinking,
            state=state,
            cfg=cfg,
            deadline=deadline,
            images=ext_images,
            vision_meta=v_meta,
        )
        if ext_err != "ok":
            return {}, ext_status, ext_err
        parsed = parse_json_response(raw_text)
        if not parsed:
            return {}, f"JSON inválido ({verifier_model})", "invalid_output"
        items = parsed.get("avaliacoes")
        if not isinstance(items, list):
            if isinstance(parsed, dict) and "imperdivel" in parsed:
                items = [parsed]
            else:
                return {}, f"Sem lista 'avaliacoes' ({verifier_model})", "invalid_output"
        used_ext_vision = bool(v_meta.get("used_vision"))
        results_by_id: dict[str, dict] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", "")).strip()
            if not item_id and len(batch) == 1:
                item_id = batch[0]["post"]["id"]
            if item_id:
                item["_stage2_used_vision"] = used_ext_vision
                results_by_id[item_id] = item
        if not results_by_id:
            return {}, f"Sem avaliações mapeáveis ({verifier_model})", "invalid_output"
        if track_metrics:
            increment_daily_metric(state, "e2_batches", cfg=cfg)
            if used_ext_vision:
                increment_daily_metric(state, "e2_batches_vision", cfg=cfg)
        return results_by_id, f"Validado em lote por {verifier_model}", "ok"

    contents: list = [prompt]
    attached_images = 0
    for cand in batch:
        pid = str((cand.get("post") or {}).get("id") or "").strip()
        img_bytes = image_cache.get(pid) if isinstance(image_cache, dict) and pid else None
        if img_bytes is None:
            img_url = (cand.get("post") or {}).get("image_url")
            if img_url:
                img_bytes = fetch_image_bytes(http, img_url)
                if img_bytes and isinstance(image_cache, dict) and pid:
                    image_cache[pid] = img_bytes
        if img_bytes:
            contents.append(f"Imagem da publicação do candidato id='{pid}':")
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))
            attached_images += 1

    config = build_verifier_config(thinking_level)
    try:
        log.info(
            "A executar 2.ª auditoria em lote (%d item(ns), %d imagem(ns)) com %s (thinking=%s)...",
            len(batch),
            attached_images,
            verifier_model,
            thinking_level or "default",
        )
        used_vision = attached_images > 0
        try:
            response = client.models.generate_content(
                model=verifier_model,
                contents=contents if attached_images else prompt,
                config=config,
            )
        except genai_errors.APIError as exc:
            if exc.code == 400 and (thinking_level or attached_images):
                log.warning(
                    "Modelo %s rejeitou pedido multimodal/thinking (400) — a tentar apenas texto sem thinking_config.",
                    verifier_model,
                )
                used_vision = False
                response = client.models.generate_content(
                    model=verifier_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.1),
                )
            else:
                raise

        parsed = parse_json_response((response.text or "").strip())
        if not parsed:
            return {}, f"JSON inválido ({verifier_model})", "invalid_output"

        items = parsed.get("avaliacoes")
        if not isinstance(items, list):
            if isinstance(parsed, dict) and "imperdivel" in parsed:
                items = [parsed]
            else:
                return {}, f"Sem lista 'avaliacoes' ({verifier_model})", "invalid_output"

        results_by_id: dict[str, dict] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", "")).strip()
            if not item_id and len(batch) == 1:
                item_id = batch[0]["post"]["id"]
            if item_id:
                item["_stage2_used_vision"] = used_vision
                results_by_id[item_id] = item

        if not results_by_id:
            return {}, f"Sem avaliações mapeáveis ({verifier_model})", "invalid_output"
        if track_metrics:
            increment_daily_metric(state, "e2_batches", cfg=cfg)
            if used_vision:
                increment_daily_metric(state, "e2_batches_vision", cfg=cfg)
        return results_by_id, f"Validado em lote por {verifier_model}", "ok"
    except genai_errors.APIError as exc:
        if exc.code in (400, 401, 403, 404):
            log.warning(
                "Modelo %s rejeitado (%s) — a saltar no pool (verifica o nome em filters.json).",
                verifier_model,
                exc.code,
            )
            return {}, f"Erro {exc.code} ({verifier_model})", "bad_model"
        if exc.code == 429 or "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
            q_kind, q_wait_s, q_detail = classify_gemini_429(exc, cfg)
            if q_kind in ("rpd", "tpd"):
                log.warning(
                    "Quota diária (%s) esgotada em %s — failover imediato e pausa até às 08:00. Detalhe API: %s",
                    q_kind.upper(),
                    verifier_model,
                    q_detail,
                )
                if state is not None:
                    record_model_quota_block(state, verifier_model, q_kind, detail=q_detail)
                return {}, f"Quota diária {q_kind.upper()} esgotada ({verifier_model})", "quota_blocked"
            if q_kind == "cooldown":
                log.warning(
                    "Limite 429 prolongado em %s — pausa temporária de %d min (sem bloqueio diário). Detalhe API: %s",
                    verifier_model,
                    max(1, int(round(q_wait_s / 60))),
                    q_detail,
                )
                if state is not None:
                    record_model_quota_block(state, verifier_model, "cooldown", wait_s=q_wait_s, detail=q_detail)
                return {}, f"Pausa temporária 429 ({verifier_model})", "quota_blocked"
            log.warning(
                "Modelo %s com limite 429 — failover imediato. Detalhe API: %s",
                verifier_model,
                q_detail,
            )
            return {}, f"Indisponível 429 ({verifier_model})", "transient"
        if exc.code in (500, 502, 503, 504):
            log.warning(
                "Modelo %s indisponível (%s) — failover imediato (sem descontar quota local).",
                verifier_model,
                exc.code,
            )
            return {}, f"Indisponível {exc.code} ({verifier_model})", "server_unavailable"
        log.warning("Modelo %s indisponível (%s) — failover imediato.", verifier_model, exc.code)
        return {}, f"Indisponível {exc.code} ({verifier_model})", "transient"
    except Exception as exc:
        log.warning("Timeout/erro em %s (%s) — failover imediato.", verifier_model, exc)
        return {}, f"Timeout/erro ({verifier_model})", "transient"


def verify_deals_with_pool(
    client: genai.Client,
    http: httpx.Client,
    batch: list[dict],
    candidate_models: list[str],
    fallback_set: set[str],
    state: dict,
    cfg: dict,
    disabled_verifiers: set[str],
    deadline: float | None = None,
    image_cache: dict[str, bytes] | None = None,
    track_metrics: bool = True,
) -> tuple[dict[str, dict], str, bool]:
    usage = state.setdefault("verifier_usage", {})
    exhausted = state.setdefault("exhausted_models", {})
    had_transient = False
    skipped_self_audit = False
    last_status = "Sem modelos disponíveis no pool"

    for model_name in candidate_models:
        if deadline is not None and time.monotonic() >= (deadline - 8.0):
            log.warning("Pool: limite global de tempo da 2.ª auditoria atingido — a guardar progresso.")
            return {}, "Limite de tempo da 2.ª auditoria atingido", True
        if model_name in disabled_verifiers:
            continue
        if is_external_llm_model(model_name) and not has_external_llm_key(model_name):
            continue

        norm_verifier = _canonical_model_base(model_name)
        eligible_batch = [
            c
            for c in batch
            if _canonical_model_base(str((c or {}).get("stage1_model") or "")) != norm_verifier
        ]
        if not eligible_batch:
            log.info(
                "Pool: %s igual ao modelo da Etapa 1 neste lote — a saltar auto-auditoria.",
                model_name,
            )
            skipped_self_audit = True
            continue
        if len(eligible_batch) < len(batch):
            log.info(
                "Pool: %s excluiu %d candidato(s) avaliado(s) pelo mesmo modelo na Etapa 1 (anti-auto-auditoria).",
                model_name,
                len(batch) - len(eligible_batch),
            )
            skipped_self_audit = True

        model_day_start = get_model_day_start_ts(model_name)
        block_info = get_model_exhaustion_info(exhausted, model_name)
        if block_info is not None:
            b_kind = block_info.get("kind", "daily")
            if b_kind == "cooldown":
                log.info(
                    "Pool: %s em pausa temporária (%d min restantes) — a avançar.",
                    model_name,
                    block_info.get("remaining_min", 1),
                )
            else:
                b_lbl = b_kind.upper() if b_kind in ("rpd", "tpd") else "diária"
                log.info("Pool: %s esgotado hoje (%s) — a avançar.", model_name, b_lbl)
            continue

        ts_list = [t for t in usage.get(model_name, []) if to_float(t, 0.0) >= model_day_start]
        usage[model_name] = ts_list
        cap = get_verifier_model_cap(model_name, fallback_set, cfg)
        ext_prov = get_external_llm_provider(model_name)
        if ext_prov and EXTERNAL_LLM_PROVIDERS[ext_prov].get("shared_cap"):
            prov_used = get_provider_daily_usage_count(usage, ext_prov)
            if cap > 0 and prov_used >= cap:
                log.info(
                    "Pool: %s (%s) no teto diário partilhado (%d/%d) — a avançar.",
                    model_name,
                    EXTERNAL_LLM_PROVIDERS[ext_prov]["label"],
                    prov_used,
                    cap,
                )
                continue
        if cap > 0 and len(ts_list) >= cap:
            log.info("Pool: %s no teto diário (%d/%d) — a avançar.", model_name, len(ts_list), cap)
            continue

        ts_list.append(time.time())
        results_by_id, status, err_kind = verify_deals_batch_single(
            client,
            http,
            eligible_batch,
            model_name,
            cfg,
            state=state,
            deadline=deadline,
            image_cache=image_cache,
            track_metrics=track_metrics,
        )
        if err_kind == "ok":
            return results_by_id, f"{status} ({len(ts_list)}/{cap} hoje)", False

        last_status = status
        if err_kind != "time_budget":
            record_model_error(state, model_name, classify_model_error_bucket(err_kind, status), cfg=cfg)
        if err_kind == "time_budget":
            ts_list.pop()
            return {}, "Limite de tempo da 2.ª auditoria atingido", True
        if err_kind == "bad_model":
            ts_list.pop()
            disabled_verifiers.add(model_name)
        elif err_kind in ("daily_exhausted", "quota_blocked"):
            ts_list.pop()
            if err_kind == "daily_exhausted" and not is_model_blocked(exhausted, model_name):
                record_model_quota_block(state, model_name, "rpd")
            disabled_verifiers.add(model_name)
            had_transient = True
        elif err_kind == "server_unavailable":
            ts_list.pop()
            had_transient = True
            disabled_verifiers.add(model_name)
        elif err_kind == "transient":
            ts_list.pop()
            had_transient = True
            disabled_verifiers.add(model_name)
        elif err_kind == "invalid_output":
            ts_list.pop()
            had_transient = True
            disabled_verifiers.add(model_name)
        else:
            ts_list.pop()
            had_transient = True

    if skipped_self_audit and last_status == "Sem modelos disponíveis no pool":
        last_status = "Sem auditor distinto da Etapa 1 disponível"
    return {}, last_status, had_transient


def format_amazon_eu_alt_parts(eu_alt: dict | None) -> tuple[str, str]:
    if not isinstance(eu_alt, dict):
        return "", ""
    store = str(eu_alt.get("store") or "").strip()
    url = normalize_http_url(str(eu_alt.get("url") or ""))
    local_p = to_float(eu_alt.get("local_price_eur"), 0.0)
    est_tot = to_float(eu_alt.get("est_total_eur"), 0.0)
    sav = to_float(eu_alt.get("savings_vs_es_eur"), 0.0)
    if not store or local_p <= 0 or est_tot <= 0:
        return "", ""
    esc = html.escape
    ship = to_float(eu_alt.get("shipping_eur"), 0.0)
    cost_note = "c/ IVA 23% e portes" if ship > 0 else "c/ IVA 23%"
    sav_txt = f" · poupas {sav:.2f} €" if sav > 0 else ""
    plain = f"Mais barato na Amazon EU: {store} — {local_p:.2f} € (~{est_tot:.2f} € {cost_note}{sav_txt})"
    store_html = f'<a href="{esc(url, quote=True)}">{esc(store)}</a>' if _valid_http_url(url) else esc(store)
    html_line = (
        f"<b>Mais barato na Amazon EU:</b> {store_html} — <b>{local_p:.2f} €</b> "
        f"(~{est_tot:.2f} € {esc(cost_note)}{esc(sav_txt)})"
    )
    return plain, html_line


def format_deal_telegram_html(
    ch_name: str,
    verdict: dict,
    has_photo: bool,
    stage1_model: str = "",
    audit_status: str = "",
    search_meta: dict | None = None,
    tg_url: str = "",
    channel_history_summary: str = "",
    amazon_eu_alt: dict | None = None,
    cfg: dict | None = None,
    force_super: bool | None = None,
) -> str:
    esc = html.escape
    max_units = 1015 if has_photo else 3900
    super_deal = (
        bool(force_super)
        if force_super is not None
        else is_super_deal(verdict, cfg=cfg, search_meta=search_meta)
    )
    badge_plain = "🔥 IMPERDÍVEL" if super_deal else "✅ COMPENSA"
    badge_html = "🔥 <b>IMPERDÍVEL</b>" if super_deal else "✅ <b>COMPENSA</b>"

    produto = truncate_smart_utf16(
        str(verdict.get("produto") or "Oferta").strip(),
        140 if has_photo else 240,
    )
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    conf = str(verdict.get("confianca", "alta")).strip().lower() or "alta"
    cond = truncate_smart_utf16(
        str(verdict.get("condicoes") or "Nenhuma").strip(),
        120 if has_photo else 240,
    )
    fontes = truncate_smart_utf16(
        str(verdict.get("fontes") or "").strip(),
        220 if has_photo else 320,
    )
    qualidade = truncate_smart_utf16(
        format_quality_value_text(verdict),
        180 if has_photo else 240,
    )
    just = truncate_smart_utf16(
        str(verdict.get("justificacao") or "").strip(),
        450 if has_photo else 600,
    )
    hist_tag = " | Mínimo histórico" if verdict.get("minimo_historico_real") else ""

    if promo > 0 and mkt > promo:
        poup = round(mkt - promo, 2)
        disc = round((poup / mkt) * 100)
        price_plain = f"Promo: {promo:.2f} € | Habitual: {mkt:.2f} € (-{disc}% / poupas {poup:.2f} €){hist_tag}"
        price_html = (
            f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> {mkt:.2f} € "
            f"(<b>-{disc}%</b> / poupas {poup:.2f} €){esc(hist_tag)}"
        )
    else:
        p_promo = str(verdict.get("preco_promo_eur", "?"))
        p_mkt = str(verdict.get("preco_mercado_habitual_eur", "?"))
        poup_s = str(verdict.get("poupanca_eur", "?"))
        disc_s = str(verdict.get("desconto_real_pct", "?"))
        price_plain = f"Promo: {p_promo} € | Habitual: {p_mkt} € (-{disc_s}% / poupas {poup_s} €){hist_tag}"
        price_html = (
            f"<b>Promo:</b> {esc(p_promo)} € | <b>Habitual:</b> {esc(p_mkt)} € "
            f"(<b>-{esc(disc_s)}%</b> / poupas {esc(poup_s)} €){esc(hist_tag)}"
        )

    sources_used = format_search_sources_label(search_meta, compact=has_photo)
    store_links = get_store_links(search_meta, max_links=5, verdict=verdict)
    ch_hist = truncate_smart_utf16(str(channel_history_summary or "").strip(), 110 if has_photo else 180)
    s1_label = (stage1_model or "-").strip()
    if has_photo:
        audit_label = truncate_utf16(format_compact_audit_status(audit_status), 75)
        footer_core = f"Pesquisa: {sources_used} | E1: {s1_label} | Aud: {audit_label}"
    else:
        audit_label = truncate_utf16((audit_status or "-").strip(), 110)
        footer_core = f"Pesquisa: {sources_used} | Etapa 1: {s1_label} | Auditoria: {audit_label}"
    hashtag_suffix = " #imperdivel" if super_deal else ""
    footer_plain = f"{footer_core}{hashtag_suffix}"
    footer_html = f"<i>{esc(footer_core)}</i>{hashtag_suffix}"

    eu_alt_plain, eu_alt_html = format_amazon_eu_alt_parts(amazon_eu_alt)
    norm_tg_url = normalize_http_url(tg_url)
    # In photo captions, omit the redundant "Publicação original:" text line since the "Ver post" button already links to tg_url
    show_tg_link_line = (not has_photo) and _valid_http_url(norm_tg_url)
    tg_link_text = norm_tg_url.removeprefix("https://").removeprefix("http://") if show_tg_link_line else ""

    def _build_plain(p: str, c: str, f: str, links: list[dict], eu_p: str, h: str, q: str, j: str) -> str:
        pl = [
            f"{badge_plain} — {_neutralize_bare_domains(p)}",
            price_plain,
            f"Origem: {_neutralize_bare_domains(ch_name)} | Confiança: {conf} | Condições: {_neutralize_bare_domains(c)}",
        ]
        if f:
            pl.append(f"Referências: {_neutralize_bare_domains(f)}")
        if links:
            pl.append(f"Lojas pesquisadas: {' · '.join(item['label'] for item in links)}")
        if eu_p:
            pl.append(eu_p)
        if h:
            pl.append(f"Histórico canais: {h}")
        if q:
            pl.append(f"Qualidade/preço: {_neutralize_bare_domains(q)}")
        if j:
            pl.extend(["", _neutralize_bare_domains(j)])
        if show_tg_link_line:
            pl.extend(["", f"Publicação original: {tg_link_text}"])
        pl.extend(["", footer_plain])
        return "\n".join(pl)

    # Fit strictly inside Telegram UTF-16 visible length limit without cutting HTML tags or splitting words
    def _overflow() -> int:
        return utf16_len(_build_plain(produto, cond, fontes, store_links, eu_alt_plain, ch_hist, qualidade, just)) - max_units

    if _overflow() > 0 and just:
        just = truncate_smart_utf16(just, max(120, utf16_len(just) - _overflow()))
    if _overflow() > 0 and qualidade:
        qualidade = truncate_smart_utf16(qualidade, max(60, utf16_len(qualidade) - _overflow()))
    if _overflow() > 0 and fontes:
        fontes = truncate_smart_utf16(fontes, max(60, utf16_len(fontes) - _overflow()))
    if _overflow() > 0 and cond:
        cond = truncate_smart_utf16(cond, max(25, utf16_len(cond) - _overflow()))
    if _overflow() > 0 and ch_hist:
        ch_hist = ""
    while store_links and _overflow() > 0:
        store_links.pop()
    if _overflow() > 0 and just:
        just = truncate_smart_utf16(just, max(0, utf16_len(just) - _overflow()))
    if _overflow() > 0 and qualidade:
        qualidade = truncate_smart_utf16(qualidade, max(0, utf16_len(qualidade) - _overflow()))
    if _overflow() > 0 and fontes:
        fontes = truncate_smart_utf16(fontes, max(0, utf16_len(fontes) - _overflow()))

    lines = [
        f"{badge_html} — <b>{_esc_tg_text(produto)}</b>",
        price_html,
        f"<b>Origem:</b> {_esc_tg_text(ch_name)} | <b>Confiança:</b> {esc(conf)} | <b>Condições:</b> {_esc_tg_text(cond)}",
    ]
    if fontes:
        lines.append(f"<b>Referências:</b> {_esc_tg_text(fontes)}")
    if store_links:
        links_html = " · ".join(
            f'<a href="{esc(item["url"], quote=True)}">{esc(item["label"])}</a>'
            for item in store_links
        )
        lines.append(f"<b>Lojas pesquisadas:</b> {links_html}")
    if eu_alt_html:
        lines.append(eu_alt_html)
    if ch_hist:
        lines.append(f"<b>Histórico canais:</b> {esc(ch_hist)}")
    if qualidade:
        lines.append(f"<b>Qualidade/preço:</b> {_esc_tg_text(qualidade)}")
    if just:
        lines.extend(["", _esc_tg_text(just)])
    if show_tg_link_line:
        lines.extend(
            ["", f'<b>Publicação original:</b> <a href="{esc(norm_tg_url, quote=True)}">{esc(tg_link_text)}</a>']
        )
    lines.extend(["", footer_html])
    return "\n".join(lines)


def send_deal_alert(
    http: httpx.Client,
    cand: dict,
    verdict: dict,
    audit_status: str,
    stage1_model: str,
    run_url: str,
    image_cache: dict[str, bytes],
    cfg: dict | None = None,
) -> bool:
    ch_name = cand["channel_name"]
    rescued_offer = cand.get("amazon_eu_offer") if cand.get("amazon_eu_rescued") else None
    display_ch_name = (
        f"{ch_name} (via {rescued_offer['store']})"
        if isinstance(rescued_offer, dict) and rescued_offer.get("store")
        else ch_name
    )
    eu_alt = None if rescued_offer else cand.get("amazon_eu_alt")
    post = cand["post"]
    final_url = cand["final_url"]
    pid = post["id"]

    image_bytes = image_cache.get(pid)
    if image_bytes is None and post.get("image_url"):
        image_bytes = fetch_image_bytes(http, post.get("image_url"))

    s_meta = cand.get("search_meta") or {}
    verify_store_links_before_send(http, s_meta, verdict=verdict, max_links=5)
    is_super = is_super_deal(verdict, cfg=cfg, search_meta=s_meta)
    tier_label = "IMPERDÍVEL" if is_super else "COMPENSA"

    html_msg = format_deal_telegram_html(
        ch_name=display_ch_name,
        verdict=verdict,
        has_photo=bool(image_bytes),
        stage1_model=stage1_model,
        audit_status=audit_status,
        search_meta=s_meta,
        tg_url=post.get("tg_url", ""),
        channel_history_summary=str(cand.get("channel_history_summary") or ""),
        amazon_eu_alt=eu_alt,
        cfg=cfg,
    )
    send_telegram(
        http,
        html_text=html_msg,
        image_bytes=image_bytes,
        deal_url=final_url or post.get("url", ""),
        tg_url=post.get("tg_url", ""),
        run_url=run_url,
        image_url=post.get("image_url") or "",
    )
    log.info(
        "[%s] PUBLICADO NO TELEGRAM [%s] (%s | %s): %s (-%s%% / %s EUR)",
        ch_name,
        tier_label,
        stage1_model,
        audit_status,
        verdict.get("produto", "Oferta"),
        verdict.get("desconto_real_pct", "?"),
        verdict.get("poupanca_eur", "?"),
    )
    return is_super


def find_alerted_duplicate(
    cand: dict,
    verdict: dict,
    state: dict,
    cfg: dict | None = None,
) -> str | None:
    cooldown_key = cand.get("cooldown_key")
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    drop_pct = to_float((cfg or {}).get("price_drop_bypass_pct", 10), 10.0)
    blocked, _prev_p = is_cooldown_blocked(
        state.get("alerted_items", {}),
        cooldown_key,
        promo if promo > 0 else None,
        drop_pct=drop_pct,
    )
    if blocked:
        return f"chave {cooldown_key}"

    alerted_fps = state.get("alerted_fingerprints", [])
    if not alerted_fps:
        return None

    verdict_fp = build_verdict_fingerprint(verdict)
    dup = find_duplicate_fingerprint(verdict_fp, alerted_fps)
    if dup:
        return f"produto '{dup.get('produto') or dup.get('post_id', '?')}' ({dup.get('channel', '?')})"

    post_text = (cand.get("post") or {}).get("text", "")
    if post_text:
        post_fp = extract_product_fingerprint(post_text)
        if promo > 0:
            post_fp["price"] = round(promo, 2)
        dup_post = find_duplicate_fingerprint(post_fp, alerted_fps)
        if dup_post:
            return f"post '{dup_post.get('produto') or dup_post.get('post_id', '?')}' ({dup_post.get('channel', '?')})"

    return None


def record_alerted(cand: dict, verdict: dict, state: dict) -> None:
    now_ts = time.time()
    cooldown_key = cand.get("cooldown_key")
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    if cooldown_key:
        state.setdefault("alerted_items", {})[cooldown_key] = make_cooldown_entry(
            now_ts, promo if promo > 0 else None
        )

    alerted_fps = state.setdefault("alerted_fingerprints", [])
    ch_name = cand.get("channel_name", "?")
    pid = (cand.get("post") or {}).get("id", "")
    produto = str(verdict.get("produto", "")).strip()

    verdict_fp = build_verdict_fingerprint(verdict)
    if len(verdict_fp.get("tokens", [])) >= 2:
        alerted_fps.append(
            {
                **verdict_fp,
                "ts": now_ts,
                "channel": ch_name,
                "post_id": pid,
                "produto": produto,
            }
        )


def format_watchlist_telegram_html(
    ch_name: str,
    verdict: dict,
    wl_match: dict,
    stage1_model: str = "",
    audit_status: str = "",
    search_meta: dict | None = None,
    tg_url: str = "",
    channel_history_summary: str = "",
) -> str:
    esc = html.escape
    produto = truncate_utf16(str(verdict.get("produto") or "Oferta").strip(), 220)
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    conf = str(verdict.get("confianca", "baixa")).strip().lower()
    cond = truncate_utf16(str(verdict.get("condicoes") or "Nenhuma").strip(), 200)
    fontes = truncate_utf16(str(verdict.get("fontes") or "").strip(), 240)
    qualidade = truncate_utf16(format_quality_value_text(verdict), 200)
    just = truncate_utf16(str(verdict.get("justificacao") or "").strip(), 500)

    term = str(wl_match.get("term") or "").strip()
    target_max = to_float(wl_match.get("max_price"), 0.0)
    rule_txt = f"{term} (≤ {target_max:.2f} €)" if target_max > 0 else term

    if promo > 0 and mkt > promo:
        poup = round(mkt - promo, 2)
        disc = round((poup / mkt) * 100)
        price_html = (
            f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> {mkt:.2f} € "
            f"(<b>-{disc}%</b> / poupas {poup:.2f} €)"
        )
    elif promo > 0:
        price_html = f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> indisponível"
    else:
        price_html = "<b>Preço:</b> consultar oferta"

    sources_used = format_search_sources_label(search_meta)
    store_links = get_store_links(search_meta, max_links=5, verdict=verdict)
    norm_tg_url = normalize_http_url(tg_url)
    has_tg_link = _valid_http_url(norm_tg_url)
    tg_link_text = norm_tg_url.removeprefix("https://").removeprefix("http://") if has_tg_link else ""

    lines = [
        f"🎯 <b>WATCHLIST</b> ({esc(rule_txt)}) — <b>{_esc_tg_text(produto)}</b>",
        price_html,
        f"<b>Origem:</b> {_esc_tg_text(ch_name)} | <b>Confiança:</b> {esc(conf)} | <b>Condições:</b> {_esc_tg_text(cond)}",
    ]
    if fontes:
        lines.append(f"<b>Referências:</b> {_esc_tg_text(fontes)}")
    if store_links:
        links_html = " · ".join(
            f'<a href="{esc(item["url"], quote=True)}">{esc(item["label"])}</a>'
            for item in store_links
        )
        lines.append(f"<b>Lojas pesquisadas:</b> {links_html}")
    ch_hist = truncate_utf16(str(channel_history_summary or "").strip(), 180)
    if ch_hist:
        lines.append(f"<b>Histórico canais:</b> {esc(ch_hist)}")
    if qualidade:
        lines.append(f"<b>Qualidade/preço:</b> {_esc_tg_text(qualidade)}")
    if just:
        lines.extend(["", _esc_tg_text(just)])
    if has_tg_link:
        lines.extend(
            ["", f'<b>Publicação original:</b> <a href="{esc(norm_tg_url, quote=True)}">{esc(tg_link_text)}</a>']
        )
    lines.extend(
        [
            "",
            f"<i>Pesquisa: {esc(sources_used)} | Etapa 1: {esc(stage1_model or '-')} | Auditoria: {esc(truncate_utf16(audit_status or '-', 110))}</i>",
        ]
    )
    return "\n".join(lines)


def send_watchlist_alert(
    http: httpx.Client,
    cand: dict,
    verdict: dict,
    wl_match: dict,
    audit_status: str,
    stage1_model: str,
    run_url: str,
    cfg: dict,
) -> None:
    admin_ids = sorted(get_allowed_admin_ids(cfg))
    if not admin_ids:
        return
    post = cand["post"]
    final_url = cand.get("final_url") or post.get("url", "")
    s_meta = cand.get("search_meta") or {}
    verify_store_links_before_send(http, s_meta, verdict=verdict, max_links=5)
    html_msg = format_watchlist_telegram_html(
        ch_name=cand["channel_name"],
        verdict=verdict,
        wl_match=wl_match,
        stage1_model=stage1_model,
        audit_status=audit_status,
        search_meta=s_meta,
        tg_url=post.get("tg_url", ""),
        channel_history_summary=str(cand.get("channel_history_summary") or ""),
    )
    for admin_id in admin_ids:
        try:
            send_telegram(
                http,
                html_text=html_msg,
                deal_url=final_url,
                tg_url=post.get("tg_url", ""),
                run_url=run_url,
                chat_id=admin_id,
            )
        except Exception as exc:
            log.warning("Falha ao enviar alerta watchlist para %s: %s", admin_id, exc)
    log.info(
        "[%s] ALERTA WATCHLIST (%s) enviado no privado: %s (%.2f EUR)",
        cand["channel_name"],
        wl_match.get("term", "?"),
        verdict.get("produto", "Oferta"),
        to_float(verdict.get("preco_promo_eur"), 0.0),
    )


def format_single_source_telegram_html(
    ch_name: str,
    verdict: dict,
    has_photo: bool,
    stage1_model: str = "",
    audit_status: str = "",
    search_meta: dict | None = None,
    tg_url: str = "",
    channel_history_summary: str = "",
) -> str:
    esc = html.escape
    max_units = 1015 if has_photo else 3900
    produto = truncate_smart_utf16(
        str(verdict.get("produto") or "Oferta").strip(),
        140 if has_photo else 240,
    )
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    cond = truncate_smart_utf16(
        str(verdict.get("condicoes") or "Nenhuma").strip(),
        100 if has_photo else 220,
    )
    fontes = truncate_smart_utf16(
        str(verdict.get("fontes") or "").strip(),
        200 if has_photo else 300,
    )
    qualidade = truncate_smart_utf16(
        format_quality_value_text(verdict),
        160 if has_photo else 220,
    )
    raw_just = re.sub(r"\s*\[Bloqueado Python[^\]]*\]", "", str(verdict.get("justificacao") or ""), flags=re.IGNORECASE).strip()
    just = truncate_smart_utf16(raw_just, 380 if has_photo else 550)

    if promo > 0 and mkt > promo:
        poup = round(mkt - promo, 2)
        disc = round((poup / mkt) * 100)
        price_plain = f"Promo: {promo:.2f} € | Habitual: {mkt:.2f} € (-{disc}% / poupas {poup:.2f} €)"
        price_html = (
            f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> {mkt:.2f} € "
            f"(<b>-{disc}%</b> / poupas {poup:.2f} €)"
        )
    elif promo > 0:
        price_plain = f"Promo: {promo:.2f} € | Habitual: indisponível"
        price_html = f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> indisponível"
    else:
        price_plain = "Preço: consultar oferta"
        price_html = "<b>Preço:</b> consultar oferta"

    sources_used = format_search_sources_label(search_meta, compact=has_photo)
    store_links = get_store_links(search_meta, max_links=3, verdict=verdict)
    ch_hist = truncate_smart_utf16(str(channel_history_summary or "").strip(), 100 if has_photo else 180)
    s1_label = (stage1_model or "-").strip()
    if has_photo:
        audit_label = truncate_utf16(format_compact_audit_status(audit_status), 70)
        footer_core = f"Pesquisa: {sources_used} | E1: {s1_label} | Aud: {audit_label}"
    else:
        audit_label = truncate_utf16((audit_status or "-").strip(), 110)
        footer_core = f"Pesquisa: {sources_used} | Etapa 1: {s1_label} | Auditoria: {audit_label}"
    hint_plain = "Responde /publicar para enviar para o canal."
    hint_html = "<i>Responde</i> <code>/publicar</code> <i>para enviar para o canal.</i>"

    norm_tg_url = normalize_http_url(tg_url)
    show_tg_link_line = (not has_photo) and _valid_http_url(norm_tg_url)
    tg_link_text = norm_tg_url.removeprefix("https://").removeprefix("http://") if show_tg_link_line else ""

    def _build_plain(p: str, c: str, f: str, links: list[dict], h: str, q: str, j: str) -> str:
        pl = [
            f"⚠️ 1 FONTE (revisão privada) — {_neutralize_bare_domains(p)}",
            price_plain,
            f"Origem: {_neutralize_bare_domains(ch_name)} | Confiança: baixa (1 fonte) | Condições: {_neutralize_bare_domains(c)}",
        ]
        if f:
            pl.append(f"Referências: {_neutralize_bare_domains(f)}")
        if links:
            pl.append(f"Lojas pesquisadas: {' · '.join(item['label'] for item in links)}")
        if h:
            pl.append(f"Histórico canais: {h}")
        if q:
            pl.append(f"Qualidade/preço: {_neutralize_bare_domains(q)}")
        if j:
            pl.extend(["", _neutralize_bare_domains(j)])
        if show_tg_link_line:
            pl.extend(["", f"Publicação original: {tg_link_text}"])
        pl.extend(["", footer_core, hint_plain])
        return "\n".join(pl)

    def _overflow() -> int:
        return utf16_len(_build_plain(produto, cond, fontes, store_links, ch_hist, qualidade, just)) - max_units

    if _overflow() > 0 and just:
        just = truncate_smart_utf16(just, max(100, utf16_len(just) - _overflow()))
    if _overflow() > 0 and qualidade:
        qualidade = truncate_smart_utf16(qualidade, max(50, utf16_len(qualidade) - _overflow()))
    if _overflow() > 0 and fontes:
        fontes = truncate_smart_utf16(fontes, max(50, utf16_len(fontes) - _overflow()))
    if _overflow() > 0 and ch_hist:
        ch_hist = ""
    while store_links and _overflow() > 0:
        store_links.pop()
    if _overflow() > 0 and just:
        just = truncate_smart_utf16(just, max(0, utf16_len(just) - _overflow()))

    lines = [
        f"⚠️ <b>1 FONTE (revisão privada)</b> — <b>{_esc_tg_text(produto)}</b>",
        price_html,
        f"<b>Origem:</b> {_esc_tg_text(ch_name)} | <b>Confiança:</b> baixa (1 fonte) | <b>Condições:</b> {_esc_tg_text(cond)}",
    ]
    if fontes:
        lines.append(f"<b>Referências:</b> {_esc_tg_text(fontes)}")
    if store_links:
        links_html = " · ".join(
            f'<a href="{esc(item["url"], quote=True)}">{esc(item["label"])}</a>'
            for item in store_links
        )
        lines.append(f"<b>Lojas pesquisadas:</b> {links_html}")
    if ch_hist:
        lines.append(f"<b>Histórico canais:</b> {esc(ch_hist)}")
    if qualidade:
        lines.append(f"<b>Qualidade/preço:</b> {_esc_tg_text(qualidade)}")
    if just:
        lines.extend(["", _esc_tg_text(just)])
    if show_tg_link_line:
        lines.extend(
            ["", f'<b>Publicação original:</b> <a href="{esc(norm_tg_url, quote=True)}">{esc(tg_link_text)}</a>']
        )
    lines.extend(["", f"<i>{esc(footer_core)}</i>", hint_html])
    return "\n".join(lines)


def send_single_source_alert(
    http: httpx.Client,
    cand: dict,
    verdict: dict,
    audit_status: str,
    stage1_model: str,
    run_url: str,
    image_cache: dict[str, bytes],
    cfg: dict,
) -> bool:
    admin_ids = sorted(get_allowed_admin_ids(cfg))
    if not admin_ids:
        return False
    post = cand["post"]
    pid = post["id"]
    final_url = cand.get("final_url") or post.get("url", "")
    image_bytes = image_cache.get(pid)
    if image_bytes is None and post.get("image_url"):
        image_bytes = fetch_image_bytes(http, post.get("image_url"))

    s_meta = cand.get("search_meta") or {}
    verify_store_links_before_send(http, s_meta, verdict=verdict, max_links=3)
    html_msg = format_single_source_telegram_html(
        ch_name=cand["channel_name"],
        verdict=verdict,
        has_photo=bool(image_bytes),
        stage1_model=stage1_model,
        audit_status=audit_status,
        search_meta=s_meta,
        tg_url=post.get("tg_url", ""),
        channel_history_summary=str(cand.get("channel_history_summary") or ""),
    )
    sent_any = False
    for admin_id in admin_ids:
        try:
            send_telegram(
                http,
                html_text=html_msg,
                image_bytes=image_bytes,
                deal_url=final_url,
                tg_url=post.get("tg_url", ""),
                run_url=run_url,
                chat_id=admin_id,
                image_url=post.get("image_url") or "",
            )
            sent_any = True
        except Exception as exc:
            log.warning("Falha ao enviar alerta 1 fonte para %s: %s", admin_id, exc)
    if sent_any:
        log.info(
            "[%s] ALERTA 1 FONTE enviado no privado (%s | %s): %s (-%s%% / %s EUR)",
            cand["channel_name"],
            stage1_model,
            audit_status,
            verdict.get("produto", "Oferta"),
            verdict.get("desconto_real_pct", "?"),
            verdict.get("poupanca_eur", "?"),
        )
    return sent_any


def _extract_reply_button_urls(reply_msg: dict) -> tuple[str, str]:
    """Extrai (deal_url, tg_url) dos botões inline ou do texto de uma mensagem respondida."""
    deal_url = ""
    tg_url = ""
    rm = reply_msg.get("reply_markup")
    if isinstance(rm, dict):
        kb = rm.get("inline_keyboard")
        if isinstance(kb, list):
            for row in kb:
                if not isinstance(row, list):
                    continue
                for btn in row:
                    if not isinstance(btn, dict) or not btn.get("url"):
                        continue
                    b_txt = normalize_text(str(btn.get("text") or ""))
                    b_url = normalize_http_url(str(btn["url"]))
                    if not _valid_http_url(b_url) or _is_github_actions_log_url(b_url):
                        continue
                    if "ver post" in b_txt and not tg_url:
                        tg_url = b_url
                    elif any(tok in b_txt for tok in ("abrir oferta", "ver oferta", "comprar", "oferta")) and not deal_url:
                        deal_url = b_url
    if not deal_url:
        urls = extract_urls_from_tg_message(reply_msg)
        deal_url = pick_manual_deal_url(urls)
    if not tg_url:
        full_txt = f"{reply_msg.get('text', '')}\n{reply_msg.get('caption', '')}"
        m_tg = re.search(r"https?://t\.me/[A-Za-z0-9_]+/\d+", full_txt, re.IGNORECASE)
        if m_tg:
            tg_url = normalize_http_url(m_tg.group(0))
        else:
            m_tg_bare = re.search(r"Publica[çc][ãa]o\s+original\s*:\s*(t\.me/[A-Za-z0-9_]+/\d+)", full_txt, re.IGNORECASE)
            if m_tg_bare:
                tg_url = f"https://{m_tg_bare.group(1)}"
    return deal_url, tg_url


def parse_bot_card_for_publish(reply_msg: dict) -> dict | None:
    """Extrai os campos de qualquer cartão do bot (⚠️ 1 FONTE, ⚠️ SEM EVIDÊNCIA SUFICIENTE, etc.) para publicar no canal."""
    if not isinstance(reply_msg, dict):
        return None
    raw_text = (reply_msg.get("text") or reply_msg.get("caption") or "").replace("\u200b", "").strip()
    if not raw_text:
        return None
    non_empty = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not non_empty:
        return None

    first = non_empty[0]
    if not BOT_ALERT_PREFIX_RE.match(first):
        return None
    produto = BOT_ALERT_PREFIX_RE.sub("", first).strip()
    if not produto:
        return None

    ch_name = "Curadoria manual"
    promo_eur = 0.0
    market_eur = 0.0
    min_hist = False
    condicoes = "Nenhuma"
    fontes = ""
    valor_compra = ""
    nota_qualidade = ""
    ch_hist = ""
    stage1_model = ""
    just_parts: list[str] = []

    stop_body = False
    for ln in non_empty[1:]:
        if re.match(r"^(?:Artigo\s+identificado|Mesmo\s+artigo\s+mais\s+barato|Na\s+Vinted|Alternativa\(s\)\s+recomendada\(s\)|Responde\s+/publicar)", ln, re.IGNORECASE):
            stop_body = True
            continue
        if re.match(r"^Promo\s*:", ln, re.IGNORECASE):
            m_p = re.search(r"Promo\s*:\s*([\d.,]+)\s*€", ln, re.IGNORECASE)
            m_m = re.search(r"Habitual\s*:\s*([\d.,]+)\s*€", ln, re.IGNORECASE)
            if m_p:
                promo_eur = round(to_float(m_p.group(1), 0.0), 2)
            if m_m:
                market_eur = round(to_float(m_m.group(1), 0.0), 2)
            if "mínimo histórico" in ln.lower() or "minimo historico" in ln.lower():
                min_hist = True
        elif re.match(r"^Origem\s*:", ln, re.IGNORECASE):
            m_o = re.search(r"^Origem\s*:\s*([^|]+)", ln, re.IGNORECASE)
            if m_o:
                raw_orig = m_o.group(1).strip()
                m_enc = re.match(r"^Encaminhado\s*\((.+)\)$", raw_orig, re.IGNORECASE)
                if m_enc:
                    inner = m_enc.group(1).strip()
                    ch_name = "Curadoria manual" if inner.lower() == "manual" else inner
                elif raw_orig:
                    ch_name = raw_orig
            m_c = re.search(r"Condi[çc][õo]es\s*:\s*(.+)$", ln, re.IGNORECASE)
            if m_c:
                condicoes = m_c.group(1).strip()
        elif re.match(r"^Refer[êe]ncias\s*:", ln, re.IGNORECASE):
            fontes = re.sub(r"^Refer[êe]ncias\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
        elif re.match(r"^Hist[óo]rico\s+canais\s*:", ln, re.IGNORECASE):
            ch_hist = re.sub(r"^Hist[óo]rico\s+canais\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
        elif re.match(r"^Qualidade/pre[çc]o\s*:", ln, re.IGNORECASE):
            q_val = re.sub(r"^Qualidade/pre[çc]o\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
            if "—" in q_val:
                lvl, nota = q_val.split("—", 1)
                valor_compra = normalize_quality_rating(lvl.strip())
                nota_qualidade = nota.strip()
            else:
                valor_compra = normalize_quality_rating(q_val)
                if not valor_compra:
                    nota_qualidade = q_val
        elif re.match(r"^(?:Lojas\s+pesquisadas|Mais\s+barato\s+na\s+Amazon\s+EU|Publica[çc][ãa]o\s+original)\s*:", ln, re.IGNORECASE):
            continue
        elif re.match(r"^Pesquisa\s*:", ln, re.IGNORECASE):
            m_s1 = re.search(r"(?:Etapa\s*1|E1)\s*:\s*([^|]+)", ln, re.IGNORECASE)
            if m_s1:
                stage1_model = m_s1.group(1).strip()
            stop_body = True
        elif not stop_body:
            cleaned_ln = re.sub(r"\s*\[Bloqueado Python[^\]]*\]", "", ln, flags=re.IGNORECASE).strip()
            if cleaned_ln:
                just_parts.append(cleaned_ln)

    deal_url, tg_url = _extract_reply_button_urls(reply_msg)
    photos = reply_msg.get("photo")
    photo_file_id = ""
    if isinstance(photos, list) and photos:
        photo_file_id = str(photos[-1].get("file_id", "")).strip()

    verdict = {
        "imperdivel": True,
        "confianca": "manual",
        "minimo_historico_real": min_hist,
        "produto": produto,
        "preco_promo_eur": promo_eur,
        "preco_mercado_habitual_eur": market_eur,
        "poupanca_eur": round(market_eur - promo_eur, 2) if (promo_eur > 0 and market_eur > promo_eur) else 0.0,
        "desconto_real_pct": round(((market_eur - promo_eur) / market_eur) * 100) if (promo_eur > 0 and market_eur > promo_eur) else 0,
        "condicoes": condicoes,
        "fontes": fontes,
        "valor_compra": valor_compra,
        "nota_qualidade": nota_qualidade,
        "justificacao": " ".join(just_parts).strip(),
    }
    return {
        "channel_name": ch_name,
        "verdict": verdict,
        "store_links": _extract_store_links_from_bot_msg(reply_msg),
        "channel_history_summary": ch_hist,
        "stage1_model": stage1_model or "-",
        "deal_url": deal_url,
        "tg_url": tg_url,
        "photo_file_id": photo_file_id,
    }


def _handle_publicar_command(
    args_text: str,
    msg: dict | None,
    chat_id: int | str,
    msg_id: int | None,
    http: httpx.Client,
    state: dict,
    cfg: dict,
    run_url: str = "",
) -> None:
    esc = html.escape
    reply_msg = (msg or {}).get("reply_to_message") if isinstance(msg, dict) else None
    if not isinstance(reply_msg, dict):
        send_telegram(
            http,
            html_text=(
                "ℹ️ <b>Uso:</b> responde <code>/publicar</code> (ou <code>/publicar imperdivel</code> / "
                "<code>/publicar compensa</code>) a qualquer cartão do bot "
                "(ex.: <code>⚠️ 1 FONTE</code> ou <code>⚠️ SEM EVIDÊNCIA SUFICIENTE</code>) para o enviar para o canal."
            ),
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        return

    parsed = parse_bot_card_for_publish(reply_msg)
    if parsed is None:
        send_telegram(
            http,
            html_text="⚠️ Não consegui ler um cartão de oferta válido na mensagem respondida.",
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        return

    verdict = parsed["verdict"]
    arg_norm = normalize_text(args_text or "").strip()
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    disc = round(((mkt - promo) / mkt) * 100) if (promo > 0 and mkt > promo) else 0
    super_min = to_float(cfg.get("super_deal_min_discount_pct", 50), 50.0)
    super_hist_min = to_float(cfg.get("super_deal_hist_low_min_discount_pct", 35), 35.0)

    if arg_norm in ("imperdivel", "fire", "top", "super"):
        force_super = True
    elif arg_norm in ("compensa", "normal", "ok"):
        force_super = False
    else:
        force_super = bool(
            (disc >= super_min) or (verdict.get("minimo_historico_real") and disc >= super_hist_min)
        )

    image_bytes = (
        fetch_telegram_file_bytes(http, parsed["photo_file_id"])
        if parsed.get("photo_file_id")
        else None
    )
    search_meta = {"sources": ["manual"], "source_usage": {}, "store_links": parsed.get("store_links") or []}
    html_channel = format_deal_telegram_html(
        ch_name=parsed["channel_name"],
        verdict=verdict,
        has_photo=bool(image_bytes),
        stage1_model=parsed["stage1_model"],
        audit_status="Validado manualmente",
        search_meta=search_meta,
        tg_url=parsed.get("tg_url", ""),
        channel_history_summary=parsed.get("channel_history_summary", ""),
        cfg=cfg,
        force_super=force_super,
    )
    try:
        send_telegram(
            http,
            html_text=html_channel,
            image_bytes=image_bytes,
            deal_url=parsed.get("deal_url", ""),
            tg_url=parsed.get("tg_url", ""),
            run_url=run_url,
            chat_id=TELEGRAM_CHAT_ID,
        )
    except Exception as exc:
        log.warning("[Manual] Falha ao publicar manualmente no canal: %s", exc)
        send_telegram(
            http,
            html_text=f"⚠️ <b>Falha ao publicar no canal:</b> <code>{esc(str(exc)[:200])}</code>",
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        return

    deal_url = parsed.get("deal_url", "")
    final_u, asin = (resolve_final_url(http, deal_url) if deal_url else ("", None))
    cd_key = make_cooldown_key(final_u or deal_url, asin)
    record_alerted(
        {
            "cooldown_key": cd_key,
            "channel_name": parsed["channel_name"],
            "post": {"id": f"manual_pub/{msg_id or int(time.time())}"},
        },
        verdict,
        state,
    )
    increment_daily_metric(state, "manual_published", cfg=cfg)
    tier_badge = "🔥 IMPERDÍVEL" if force_super else "✅ COMPENSA"
    log.info(
        "[Manual] PUBLICADO NO CANAL via /publicar [%s]: %s",
        tier_badge,
        verdict.get("produto", "Oferta"),
    )
    send_telegram(
        http,
        html_text=f"📣 <b>Publicado no canal</b> ({tier_badge}): {esc(verdict.get('produto', 'Oferta'))}",
        chat_id=chat_id,
        reply_to_message_id=msg_id,
    )


def format_status_telegram_html(
    state: dict,
    cfg: dict,
    ref_dt: datetime | None = None,
    title_override: str = "",
) -> str:
    esc = html.escape
    utc_start = get_utc_day_start_ts(ref_dt)
    ref_end_ts = ref_dt.timestamp() if ref_dt is not None else None
    raw_prov_errors = prune_search_provider_errors(state.get("search_provider_errors"), day_start_ts=utc_start)
    if ref_end_ts is not None:
        prov_errors = {
            k: v for k, v in raw_prov_errors.items() if to_float(v.get("ts"), 0.0) <= ref_end_ts
        }
    else:
        prov_errors = raw_prov_errors

    def _in_window(ts_val, start_ts: float) -> bool:
        t = to_float(ts_val, 0.0)
        if t < start_ts:
            return False
        if ref_end_ts is not None and t > ref_end_ts:
            return False
        return True

    prov_keys = {
        "tinysearch": bool(TINYSEARCH_API_KEY),
        "tinyfetch": bool(TINYSEARCH_API_KEY),
        "tavily": bool(TAVILY_API_KEY),
        "exa": bool(EXA_API_KEY),
        "google_shopping": bool(SERPAPI_API_KEY),
        "vinted": bool(APIFY_API_TOKEN),
        "ddgs": True,
    }

    header = title_override or "📊 <b>Estado do Monitor Ofertas</b>"
    lines = [header, ""]
    lines.append("<b>Pesquisa (hoje / mês):</b>")
    for prov in ("tinysearch", "tinyfetch", "tavily", "exa", "google_shopping", "vinted", "ddgs"):
        t_cnt, m_cnt = get_search_usage_counts(state, prov, ref_dt=ref_dt)
        cap = get_search_provider_cap(prov, cfg)
        if prov == "google_shopping":
            serp_today = len([t for t in state.get("serpapi_usage", []) if _in_window(t, utc_start)])
            t_cnt = max(t_cnt, serp_today)
            m_cnt = max(m_cnt, t_cnt)
        today_str = f"{t_cnt}/{cap}" if cap > 0 else str(t_cnt)

        status_tag = ""
        if not prov_keys.get(prov, True):
            status_tag = " ⚠️ sem chave"
        elif cap > 0 and t_cnt >= cap:
            status_tag = " ⛔ teto"
        elif prov in prov_errors:
            if prov_errors[prov].get("blocked"):
                status_tag = f" ⛔ {esc(prov_errors[prov]['reason'])} (pausa hoje)"
            else:
                status_tag = f" ⚠️ {esc(prov_errors[prov]['reason'])}"

        lines.append(f"• <code>{esc(prov)}</code>: {today_str} hoje | {m_cnt} mês{status_tag}")

    dm_row = get_daily_metrics_row(state, cfg=cfg, ref_dt=ref_dt)
    model_errs_today = dm_row.get("model_errors") if isinstance(dm_row.get("model_errors"), dict) else {}

    exhausted = state.get("exhausted_models") or {}
    s1_usage = state.get("stage1_usage") or {}
    lines.extend(["", "<b>Etapa 1 (hoje):</b>"])
    for m in get_stage1_models(cfg):
        m_start = get_model_day_start_ts(m, ref_dt=ref_dt)
        used_s1 = len([t for t in s1_usage.get(m, []) if _in_window(t, m_start)])
        s1_err_badge = format_model_errors_badge(model_errs_today.get(m))
        s1_tag = format_model_block_tag(get_model_exhaustion_info(exhausted, m, ref_dt=ref_dt))
        lines.append(f"• <code>{esc(m)}</code>: {used_s1} hoje{esc(s1_err_badge)}{s1_tag}")

    priority_v, standard_v, fallback_v = get_verifier_pools(cfg)
    all_v = list(dict.fromkeys(priority_v + standard_v + fallback_v))
    fallback_set = set(fallback_v)
    v_usage = state.get("verifier_usage") or {}
    shared_prov_totals = {
        p: get_provider_daily_usage_count(v_usage, p, ref_dt=ref_dt)
        for p, meta in EXTERNAL_LLM_PROVIDERS.items()
        if meta.get("shared_cap")
    }

    lines.extend(["", "<b>Modelos de auditoria (hoje):</b>"])
    for m in all_v:
        m_start = get_model_day_start_ts(m, ref_dt=ref_dt)
        used = len([t for t in v_usage.get(m, []) if _in_window(t, m_start)])
        cap = get_verifier_model_cap(m, fallback_set, cfg)
        ext_prov = get_external_llm_provider(m)
        block_info = get_model_exhaustion_info(exhausted, m, ref_dt=ref_dt)
        v_err_badge = format_model_errors_badge(model_errs_today.get(m))
        if ext_prov and not has_external_llm_key(m):
            tag = " ⚠️ sem chave"
        elif block_info is not None:
            tag = format_model_block_tag(block_info)
        elif ext_prov in shared_prov_totals and cap > 0 and shared_prov_totals[ext_prov] >= cap:
            tag = " ⛔ teto"
        elif cap > 0 and used >= cap:
            tag = " ⛔ teto"
        else:
            tag = ""
        lines.append(f"• <code>{esc(m)}</code>: {used}/{cap}{esc(v_err_badge)}{tag}")

    def _format_pub_detail(e_cnt: int, p_cnt: int, sp_cnt: int) -> str:
        parts: list[str] = []
        if e_cnt > 0:
            parts.append(f"{round((p_cnt / e_cnt) * 100)}%")
        if p_cnt > 0:
            comp_cnt = max(0, p_cnt - sp_cnt)
            if sp_cnt > 0:
                parts.append(f"{comp_cnt}✅ {sp_cnt}🔥")
            else:
                parts.append(f"{comp_cnt}✅")
        return f" ({' · '.join(parts)})" if parts else ""

    channels_list = get_channels(cfg)
    tot_eval = 0
    tot_seen = 0
    tot_pub = 0
    tot_super = 0
    tot_eval_m = 0
    tot_pub_m = 0
    tot_super_m = 0
    if channels_list:
        lines.extend(["", "<b>Publicações por canal (hoje | mês):</b>"])
        for ch_item in channels_list:
            ch_slug = str(ch_item.get("slug") or "").strip().lstrip("@")
            ch_label = str(ch_item.get("name") or ch_slug).strip()
            if not ch_slug:
                continue
            e_t, s_t, p_t, sp_t, e_m, p_m, sp_m = get_channel_activity_extended(
                state, ch_slug, cfg=cfg, ref_dt=ref_dt
            )
            tot_eval += e_t
            tot_seen += s_t
            tot_pub += p_t
            tot_super += sp_t
            tot_eval_m += e_m
            tot_pub_m += p_m
            tot_super_m += sp_m
            detail_t = _format_pub_detail(e_t, p_t, sp_t)
            lines.append(
                f"• <code>{esc(ch_label)}</code>: {e_t} an. · {p_t} pub.{detail_t} | {e_m} mês"
            )
        if len(channels_list) > 1:
            detail_tot = _format_pub_detail(tot_eval, tot_pub, tot_super)
            if tot_pub_m > 0:
                super_m_part = f" · {tot_super_m}🔥" if tot_super_m > 0 else ""
                month_tot = f"{tot_eval_m} mês ({tot_pub_m} pub.{super_m_part})"
            else:
                month_tot = f"{tot_eval_m} mês"
            lines.append(
                f"• <b>Total</b>: {tot_eval} an. ({tot_seen} lidas) · {tot_pub} pub.{detail_tot} | {month_tot}"
            )

    e1_cand = int(dm_row.get("e1_candidates", 0) or 0)
    e2_aud = int(dm_row.get("e2_audited", 0) or 0)
    e2_rej = int(dm_row.get("e2_rejected", 0) or 0)
    e2_batches = int(dm_row.get("e2_batches", 0) or 0)
    e2_vis = int(dm_row.get("e2_batches_vision", 0) or 0)
    amz_chk = int(dm_row.get("amz_eu_checked", 0) or 0)
    amz_chp = int(dm_row.get("amz_eu_cheaper", 0) or 0)
    amz_res = int(dm_row.get("amz_eu_rescued", 0) or 0)
    ss_priv = int(dm_row.get("ss_private_sent", 0) or 0)
    man_pub = int(dm_row.get("manual_published", 0) or 0)

    e2_block_txt = f" (E2 travou {round((e2_rej / e2_aud) * 100)}%)" if e2_aud > 0 else ""
    vis_txt = (
        f"{e2_vis}/{e2_batches} lotes ({round((e2_vis / e2_batches) * 100)}%)"
        if e2_batches > 0
        else "0 lotes"
    )
    rej_pairs = []
    for rk, rlbl in REJECTION_BUCKET_LABELS.items():
        rv = int(dm_row.get(rk, 0) or 0)
        if rv > 0:
            rej_pairs.append((rv, rlbl))
    rej_pairs.sort(key=lambda x: -x[0])
    rej_txt = " · ".join(f"{cnt} {lbl}" for cnt, lbl in rej_pairs) if rej_pairs else "sem rejeições"
    amz_txt = (
        f"{amz_chk} verif. · {amz_chp} mais baratas · {amz_res} resgates"
        if amz_chk > 0 or amz_chp > 0 or amz_res > 0
        else "0 verif."
    )

    lines.extend(
        [
            "",
            "<b>Funil e auditoria (hoje):</b>",
            f"• E1 → E2: {tot_eval} an. → {e1_cand} cand. → {tot_pub} pub.{e2_block_txt}",
            f"• Auditoria c/ imagem: {vis_txt}",
            f"• Rejeições: {rej_txt}",
            f"• Amazon EU: {amz_txt}",
            *(
                [
                    f"• Revisão privada (1 fonte): {ss_priv} env."
                    + (f" · {man_pub} pub. /publicar" if man_pub > 0 else "")
                ]
                if (ss_priv > 0 or man_pub > 0)
                else []
            ),
            "",
            f"<b>Fila 2.ª auditoria:</b> {len(state.get('pending_verify') or {})}",
            f"<b>Histórico canais (90d):</b> {len(state.get('channel_price_history') or {})} artigos",
            f"<b>Watchlist:</b> {len(state.get('watchlist') or [])} | <b>Ignorados:</b> {len(state.get('dynamic_excludes') or [])}",
        ]
    )
    return "\n".join(lines)


def _get_daily_status_tz(cfg: dict):
    tz_name = str(cfg.get("daily_status_timezone") or "Europe/Lisbon").strip() or "Europe/Lisbon"
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _parse_daily_status_time(cfg: dict) -> tuple[int, int]:
    raw = str(cfg.get("daily_status_time") or "23:55").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    return 23, 55


def maybe_send_daily_status(
    http: httpx.Client,
    state: dict,
    cfg: dict,
    allow_catchup_only: bool = False,
    now_utc: datetime | None = None,
) -> bool:
    if not cfg.get("daily_status_enabled", True):
        return False
    admin_ids = sorted(get_allowed_admin_ids(cfg))
    if not admin_ids:
        return False

    tz = _get_daily_status_tz(cfg)
    now_u = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    now_local = now_u.astimezone(tz)
    target_h, target_m = _parse_daily_status_time(cfg)
    last_sent = str(state.get("last_daily_status_date") or "").strip()
    today_str = now_local.strftime("%Y-%m-%d")

    report_date_str = ""
    report_display = ""
    ref_dt: datetime | None = None

    if allow_catchup_only:
        if now_local.hour == 0 and now_local.minute <= 30:
            yest_local = now_local - timedelta(days=1)
            yest_str = yest_local.strftime("%Y-%m-%d")
            if last_sent not in (yest_str, today_str):
                report_date_str = yest_str
                report_display = yest_local.strftime("%d/%m/%Y")
                ref_dt = yest_local.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(timezone.utc)
    else:
        if (now_local.hour, now_local.minute) >= (target_h, target_m) and last_sent != today_str:
            report_date_str = today_str
            report_display = now_local.strftime("%d/%m/%Y")
            ref_dt = None

    if not report_date_str:
        return False

    title = f"📊 <b>Resumo diário ({report_display})</b>"
    html_msg = format_status_telegram_html(state, cfg, ref_dt=ref_dt, title_override=title)
    sent_any = False
    for admin_id in admin_ids:
        try:
            send_telegram(http, html_text=html_msg, chat_id=admin_id)
            sent_any = True
        except Exception as exc:
            log.warning("Falha ao enviar resumo diário /status para %s: %s", admin_id, exc)

    if sent_any:
        state["last_daily_status_date"] = report_date_str
        log.info(
            "Resumo diário /status enviado no privado (%s%s).",
            report_date_str,
            " [recuperação pós-00:00]" if allow_catchup_only else "",
        )
    return sent_any


def format_resumo_telegram_html(state: dict) -> str:
    esc = html.escape
    rejs = state.get("recent_rejections") or []
    if not isinstance(rejs, list) or not rejs:
        return "📋 <b>Resumo de rejeições</b>\nAinda não existem rejeições registadas."

    recent = list(reversed(rejs[-15:]))[:5]
    lines = [f"📋 <b>Últimas {len(recent)} rejeições (de {len(rejs)} guardadas)</b>", ""]
    for idx, r in enumerate(recent, 1):
        if not isinstance(r, dict):
            continue
        prod = esc(str(r.get("produto") or "Produto"))
        ch = esc(str(r.get("channel") or "?"))
        promo = to_float(r.get("promo"), 0.0)
        mkt = to_float(r.get("market"), 0.0)
        disc = int(to_float(r.get("disc"), 0.0))
        conf = esc(str(r.get("conf") or "baixa"))
        stage = esc(str(r.get("stage") or "Etapa 1"))
        reason = esc(str(r.get("reason") or "Sem detalhe."))
        url = normalize_http_url(str(r.get("url") or ""))
        title_html = f'<a href="{esc(url, quote=True)}">{prod}</a>' if _valid_http_url(url) else prod

        if promo > 0 and mkt > promo:
            p_txt = f"{promo:.2f} € vs {mkt:.2f} € (-{disc}%)"
        elif promo > 0:
            p_txt = f"{promo:.2f} €"
        else:
            p_txt = "preço n/d"

        lines.append(f"<b>{idx}. {title_html}</b>")
        lines.append(f"   {p_txt} | {ch} | {stage} ({conf})")
        if reason:
            lines.append(f"   <i>{reason}</i>")
    return "\n".join(lines)


def _parse_log_command_args(
    args_text: str,
    cfg: dict,
    now_utc: datetime | None = None,
) -> tuple[str, str, bool]:
    """Interpreta argumentos de /log -> (YYYY-MM-DD, DD/MM/YYYY, only_errors)."""
    tz = _get_daily_status_tz(cfg if isinstance(cfg, dict) else {})
    now_u = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    now_local = now_u.astimezone(tz)
    target_dt = now_local
    only_errors = False

    tokens = [t.strip() for t in str(args_text or "").split() if t.strip()]
    for tok in tokens:
        low = normalize_text(tok)
        if low in ("erros", "erro", "warnings", "warn", "avisos"):
            only_errors = True
        elif low in ("ontem", "yesterday"):
            target_dt = now_local - timedelta(days=1)
        elif low in ("hoje", "today"):
            target_dt = now_local
        elif re.match(r"^\d{4}-\d{2}-\d{2}$", tok):
            try:
                target_dt = datetime.strptime(tok, "%Y-%m-%d").replace(tzinfo=tz)
            except ValueError:
                pass
        elif re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", tok):
            try:
                target_dt = datetime.strptime(tok, "%d/%m/%Y").replace(tzinfo=tz)
            except ValueError:
                pass

    return target_dt.strftime("%Y-%m-%d"), target_dt.strftime("%d/%m/%Y"), only_errors


def _filter_daily_log_errors(raw_text: str) -> tuple[str, int]:
    out_blocks: list[str] = []
    cur_header = ""
    cur_matches: list[str] = []
    total_hits = 0

    for line in raw_text.splitlines():
        if line.startswith("===== RUN "):
            if cur_matches:
                if cur_header:
                    out_blocks.append(cur_header)
                out_blocks.extend(cur_matches)
                out_blocks.append("")
            cur_header = line
            cur_matches = []
        elif " | WARNING | " in line or " | ERROR | " in line:
            cur_matches.append(line)
            total_hits += 1

    if cur_matches:
        if cur_header:
            out_blocks.append(cur_header)
        out_blocks.extend(cur_matches)

    filtered_text = "\n".join(out_blocks).strip()
    if filtered_text:
        filtered_text += "\n"
    return filtered_text, total_hits


def _handle_log_command(
    args_text: str,
    chat_id: int | str,
    msg_id: int | None,
    http: httpx.Client,
    cfg: dict,
) -> None:
    esc = html.escape
    log_dir_str = os.environ.get("DAILY_LOG_DIR", "").strip() or DAILY_LOG_DIR
    if not log_dir_str:
        send_telegram(
            http,
            html_text=(
                "⚠️ <b>Logs diários não configurados nesta execução.</b>\n"
                "Verifica se <code>DAILY_LOG_DIR</code> está definido no workflow <code>Monitor.yml</code>."
            ),
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        return

    log_dir = Path(log_dir_str)
    day_iso, day_display, only_errors = _parse_log_command_args(args_text, cfg)
    log_path = log_dir / f"{day_iso}.log"

    if not log_path.exists() or log_path.stat().st_size == 0:
        avail = sorted(
            (p.stem for p in log_dir.iterdir() if p.is_file() and re.match(r"^\d{4}-\d{2}-\d{2}\.log$", p.name)),
            reverse=True,
        ) if log_dir.exists() else []
        avail_txt = f"\nDatas disponíveis: <code>{esc(', '.join(avail[:7]))}</code>" if avail else ""
        send_telegram(
            http,
            html_text=f"ℹ️ Ainda não existem registos no log de <b>{esc(day_display)}</b> (desde as 00:00).{avail_txt}",
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        return

    raw_text = log_path.read_text(encoding="utf-8", errors="replace")
    all_lines = raw_text.splitlines()
    runs_cnt = sum(1 for ln in all_lines if ln.startswith("===== RUN "))
    warn_err_cnt = sum(1 for ln in all_lines if (" | WARNING | " in ln or " | ERROR | " in ln))

    if only_errors:
        filtered_text, hits = _filter_daily_log_errors(raw_text)
        if hits == 0 or not filtered_text:
            send_telegram(
                http,
                html_text=f"✅ Sem avisos nem erros no log de <b>{esc(day_display)}</b> ({runs_cnt} execuções desde as 00:00).",
                chat_id=chat_id,
                reply_to_message_id=msg_id,
            )
            return
        send_bytes = filtered_text.encode("utf-8")
        size_kb = max(1, (len(send_bytes) + 1023) // 1024)
        filename = f"{day_iso}-erros.log"
        caption = (
            f"⚠️ <b>Log de avisos/erros — {esc(day_display)}</b> (desde as 00:00)\n"
            f"Ocorrências: {hits} | Execuções totais: {runs_cnt} | {size_kb} KB"
        )
    else:
        send_bytes = raw_text.encode("utf-8")
        size_kb = max(1, (len(send_bytes) + 1023) // 1024)
        filename = f"{day_iso}.log"
        caption = (
            f"📄 <b>Log diário — {esc(day_display)}</b> (desde as 00:00)\n"
            f"Execuções: {runs_cnt} | Linhas: {len(all_lines)} | Avisos/erros: {warn_err_cnt} | {size_kb} KB"
        )

    try:
        send_telegram_document(
            http,
            filename=filename,
            file_bytes=send_bytes,
            caption_html=caption,
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        log.info("[Manual] Log diário enviado no privado: %s (%d KB)", filename, size_kb)
    except Exception as exc:
        log.warning("Falha ao enviar documento de log %s: %s", filename, exc)
        send_telegram(
            http,
            html_text=f"⚠️ <b>Falha ao enviar o ficheiro de log:</b> <code>{esc(str(exc)[:200])}</code>",
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )


def handle_private_command(
    cmd: str,
    args_text: str,
    sender_id: str,
    chat_id: int | str,
    msg_id: int | None,
    http: httpx.Client,
    state: dict,
    cfg: dict,
    msg: dict | None = None,
    run_url: str = "",
) -> bool:
    esc = html.escape
    base_cmd = cmd.split("@", 1)[0].lower()

    if base_cmd in ("/start", "/help", "/id", "/ping"):
        reply_txt = (
            f"🤖 <b>Monitor Ofertas — Modo Manual e Controlo</b>\n"
            f"<b>O teu ID:</b> <code>{esc(sender_id)}</code>\n\n"
            "<b>Comandos disponíveis:</b>\n"
            "• <code>/status</code> — consumos de pesquisa, modelos e fila\n"
            "• <code>/log [ontem|erros|YYYY-MM-DD]</code> — ficheiro de log diário desde as 00:00\n"
            "• <code>/resumo</code> — últimas 5 ofertas rejeitadas e motivos\n"
            "• <code>/watch termo [preço_máx]</code> — vigiar produto no privado\n"
            "• <code>/watchlist</code> | <code>/unwatch n|termo</code> — gerir watchlist\n"
            "• <code>/ignorar termo</code> | <code>/ignorados</code> | <code>/designorar n|termo</code> — gerir exclusões\n"
            "• <code>/publicar [imperdivel|compensa]</code> — (em resposta a um cartão) enviar para o canal\n\n"
            "Ou encaminha qualquer oferta para receber o veredito de preços."
        )
    elif base_cmd == "/status":
        reply_txt = format_status_telegram_html(state, cfg)
    elif base_cmd in ("/log", "/logs"):
        _handle_log_command(args_text, chat_id, msg_id, http, cfg)
        return True
    elif base_cmd in ("/publicar", "/publish"):
        _handle_publicar_command(args_text, msg, chat_id, msg_id, http, state, cfg, run_url=run_url)
        return True
    elif base_cmd == "/resumo":
        reply_txt = format_resumo_telegram_html(state)
    elif base_cmd == "/ignorar":
        term = " ".join(args_text.split()).strip()
        dyn = state.setdefault("dynamic_excludes", [])
        if not isinstance(dyn, list):
            dyn = []
            state["dynamic_excludes"] = dyn
        if not term:
            reply_txt = (
                "Uso: <code>/ignorar termo</code> (ex.: <code>/ignorar funko</code>)\n"
                f"Atualmente com {len(dyn)} exclusão(ões). Usa <code>/ignorados</code> para listar."
            )
        else:
            norm_term = normalize_text(term)
            if any(normalize_text(x) == norm_term for x in dyn):
                reply_txt = f"ℹ️ <code>{esc(term)}</code> já estava na lista de exclusões."
            else:
                dyn.append(term)
                if len(dyn) > MAX_DYNAMIC_EXCLUDES:
                    del dyn[:-MAX_DYNAMIC_EXCLUDES]
                reply_txt = f"🚫 Adicionado às exclusões: <code>{esc(term)}</code> (total: {len(dyn)})."
    elif base_cmd == "/ignorados":
        dyn = state.get("dynamic_excludes") or []
        if not dyn:
            reply_txt = "🚫 <b>Exclusões dinâmicas</b>\nLista vazia. Usa <code>/ignorar termo</code> para adicionar."
        else:
            rows = [f"{i}. <code>{esc(str(x))}</code>" for i, x in enumerate(dyn, 1)]
            reply_txt = "🚫 <b>Exclusões dinâmicas:</b>\n" + "\n".join(rows) + "\n\nRemove com <code>/designorar n</code>."
    elif base_cmd == "/designorar":
        arg = " ".join(args_text.split()).strip()
        dyn = state.setdefault("dynamic_excludes", [])
        if not isinstance(dyn, list) or not dyn:
            reply_txt = "ℹ️ A lista de exclusões está vazia."
        elif not arg:
            reply_txt = "Uso: <code>/designorar n</code> ou <code>/designorar termo</code>."
        elif arg.isdigit() and 1 <= int(arg) <= len(dyn):
            removed = dyn.pop(int(arg) - 1)
            reply_txt = f"✅ Removido das exclusões: <code>{esc(str(removed))}</code>."
        else:
            norm_arg = normalize_text(arg)
            idx = next((i for i, x in enumerate(dyn) if normalize_text(str(x)) == norm_arg), None)
            if idx is not None:
                removed = dyn.pop(idx)
                reply_txt = f"✅ Removido das exclusões: <code>{esc(str(removed))}</code>."
            else:
                reply_txt = f"⚠️ Termo <code>{esc(arg)}</code> não encontrado em <code>/ignorados</code>."
    elif base_cmd == "/watch":
        term, max_p = parse_watch_command_args(args_text)
        wl = state.setdefault("watchlist", [])
        if not isinstance(wl, list):
            wl = []
            state["watchlist"] = wl
        if not term:
            reply_txt = (
                "Uso: <code>/watch termo [preço_máx]</code>\n"
                "Exemplos:\n• <code>/watch dodot aqua pure 35</code>\n• <code>/watch roborock qrevo</code>"
            )
        else:
            wl_min_disc = int(to_float(cfg.get("watchlist_min_discount_pct", 15), 15.0))
            norm_term = normalize_text(term)
            existing = next((x for x in wl if isinstance(x, dict) and normalize_text(str(x.get("term") or "")) == norm_term), None)
            if existing is not None:
                existing["term"] = term
                existing["max_price"] = max_p
                existing["added_ts"] = int(time.time())
                action_lbl = "Atualizado"
            else:
                wl.append({"term": term, "max_price": max_p, "added_ts": int(time.time())})
                if len(wl) > MAX_WATCHLIST_ITEMS:
                    del wl[:-MAX_WATCHLIST_ITEMS]
                action_lbl = "Adicionado"
            crit = f"preço ≤ {max_p:.2f} € ou desconto ≥ {wl_min_disc}%" if max_p else f"desconto real ≥ {wl_min_disc}%"
            reply_txt = f"🎯 <b>{action_lbl} à watchlist:</b> <code>{esc(term)}</code>\nCritério: {crit}."
    elif base_cmd == "/watchlist":
        wl = state.get("watchlist") or []
        wl_min_disc = int(to_float(cfg.get("watchlist_min_discount_pct", 15), 15.0))
        if not wl:
            reply_txt = "🎯 <b>Watchlist vazia</b>\nUsa <code>/watch termo [preço_máx]</code> para adicionar."
        else:
            rows = []
            for i, item in enumerate(wl, 1):
                if not isinstance(item, dict):
                    continue
                t = esc(str(item.get("term") or ""))
                mp = to_float(item.get("max_price"), 0.0)
                crit = f"≤ {mp:.2f} € ou -{wl_min_disc}%" if mp > 0 else f"-{wl_min_disc}%"
                rows.append(f"{i}. <code>{t}</code> ({crit})")
            reply_txt = "🎯 <b>Watchlist ativa:</b>\n" + "\n".join(rows) + "\n\nRemove com <code>/unwatch n</code>."
    elif base_cmd == "/unwatch":
        arg = " ".join(args_text.split()).strip()
        wl = state.setdefault("watchlist", [])
        if not isinstance(wl, list) or not wl:
            reply_txt = "ℹ️ A watchlist está vazia."
        elif not arg:
            reply_txt = "Uso: <code>/unwatch n</code> ou <code>/unwatch termo</code>."
        elif arg.isdigit() and 1 <= int(arg) <= len(wl):
            removed = wl.pop(int(arg) - 1)
            reply_txt = f"✅ Removido da watchlist: <code>{esc(str(removed.get('term') or removed))}</code>."
        else:
            norm_arg = normalize_text(arg)
            idx = next(
                (i for i, x in enumerate(wl) if isinstance(x, dict) and normalize_text(str(x.get("term") or "")) == norm_arg),
                None,
            )
            if idx is not None:
                removed = wl.pop(idx)
                reply_txt = f"✅ Removido da watchlist: <code>{esc(str(removed.get('term') or ''))}</code>."
            else:
                reply_txt = f"⚠️ <code>{esc(arg)}</code> não encontrado na watchlist."
    else:
        return False

    send_telegram(
        http,
        html_text=reply_txt,
        chat_id=chat_id,
        reply_to_message_id=msg_id,
    )
    return True


def process_verify_group(
    client: genai.Client,
    http: httpx.Client,
    group: list[dict],
    candidate_models: list[str],
    fallback_set: set[str],
    state: dict,
    cfg: dict,
    disabled_verifiers: set[str],
    default_stage1_model: str,
    run_url: str,
    image_cache: dict[str, bytes],
    provider_state: dict | None = None,
    verify_deadline: float | None = None,
) -> None:
    max_verify_batch = int(cfg.get("max_verify_batch", 8))
    max_verify_retries = int(cfg.get("max_verify_retries", 3))
    pending_verify = state["pending_verify"]
    p_state = provider_state if isinstance(provider_state, dict) else {}

    for start in range(0, len(group), max_verify_batch):
        if verify_deadline is not None and time.monotonic() >= (verify_deadline - 10.0):
            remaining_cands = group[start:]
            for rc in remaining_cands:
                pending_verify[rc["post"]["id"]] = rc
            log.warning(
                "Limite global de tempo da 2.ª auditoria atingido — %d candidato(s) guardados na fila para a próxima execução.",
                len(remaining_cands),
            )
            break
        batch = group[start : start + max_verify_batch]
        for cand in batch:
            if verify_deadline is not None and time.monotonic() >= (verify_deadline - 12.0):
                break
            reinforce_stage2_price_evidence(http, cand, p_state, state, cfg)
            if verify_deadline is not None and time.monotonic() >= (verify_deadline - 12.0):
                break
            fetch_review_evidence(http, cand, p_state, state, cfg)
        results_by_id, audit_status, is_transient = verify_deals_with_pool(
            client,
            http,
            batch,
            candidate_models,
            fallback_set,
            state,
            cfg,
            disabled_verifiers,
            deadline=verify_deadline,
            image_cache=image_cache,
        )
        hit_time_budget = audit_status.startswith("Limite de tempo")

        for cand in batch:
            pid = cand["post"]["id"]
            ch_name = cand["channel_name"]
            used_stage1 = cand.get("stage1_model", default_stage1_model)

            if pid in results_by_id:
                pending_verify.pop(pid, None)
                increment_daily_metric(state, "e2_audited", cfg=cfg)
                audited = results_by_id[pid]
                s2_used_vis_flag = bool(audited.get("_stage2_used_vision", False))
                qual_ok = passes_quality_gate(audited, cfg)
                median_ok = apply_stage2_median_gate(audited, cand, cfg)
                if qual_ok and median_ok:
                    reconcile_audited_verdict(audited, cand, cfg)
                amz_ok = passes_amazon_reference_gate(audited, cand)
                channel_ok = qual_ok and median_ok and should_notify(audited, cfg) and amz_ok

                wl_match = cand.get("watchlist_match") or find_watchlist_match(
                    f"{cand['post'].get('text', '')}\n{audited.get('produto', '')}",
                    state.get("watchlist"),
                )
                wl_has_max = to_float((wl_match or {}).get("max_price"), 0.0) > 0
                wl_ok = (
                    bool(wl_match)
                    and qual_ok
                    and should_notify_watchlist(audited, wl_match, cfg)
                    and (wl_has_max or (median_ok and amz_ok))
                )

                cand_is_amz = bool(cand.get("is_amazon_deal")) or is_amazon_deal_context(
                    str(cand.get("final_url", "")),
                    cand.get("asin"),
                    str((cand.get("post") or {}).get("text", "")),
                )
                cand_has_hist = bool((cand.get("search_meta") or {}).get("has_amazon_history"))
                ss_ok = (
                    (not channel_ok)
                    and (not wl_ok)
                    and qual_ok
                    and qualifies_single_source_private(
                        audited,
                        cfg,
                        is_amazon_deal=cand_is_amz,
                        evidence_has_amazon_history=cand_has_hist,
                        strong_signal=bool(cand.get("strong_signal")),
                        stage1_verdict=cand.get("stage1_verdict"),
                        s2_used_vision=s2_used_vis_flag,
                    )
                )

                if channel_ok or wl_ok:
                    increment_daily_metric(state, "e2_approved", cfg=cfg)
                    dup_reason = find_alerted_duplicate(cand, audited, state, cfg)
                    if dup_reason:
                        increment_daily_metric(state, "rej_dup", cfg=cfg)
                        log.info(
                            "[%s] Ignorado antes do Telegram (duplicado de %s): %s",
                            ch_name,
                            dup_reason,
                            audited.get("produto", pid),
                        )
                        continue
                    if channel_ok:
                        if not cand.get("amazon_eu_checked") and not cand.get("amazon_eu_rescued") and cand.get("asin"):
                            eu_alt = check_amazon_eu_cheaper(
                                http=http,
                                asin=cand.get("asin"),
                                current_promo_eur=to_float(audited.get("preco_promo_eur"), 0.0),
                                final_url=str(cand.get("final_url") or ""),
                                product_label=str(audited.get("produto") or ""),
                                condicoes=str(audited.get("condicoes") or ""),
                                provider_state=p_state,
                                state=state,
                                cfg=cfg,
                                search_meta=cand.get("search_meta"),
                                market_eur=to_float(audited.get("preco_mercado_habitual_eur"), 0.0),
                            )
                            cand["amazon_eu_checked"] = True
                            if eu_alt:
                                cand["amazon_eu_alt"] = eu_alt
                        was_super = send_deal_alert(
                            http, cand, audited, audit_status, used_stage1, run_url, image_cache, cfg=cfg
                        )
                        ch_slug_pub = _resolve_cand_channel_slug(cand, cfg)
                        if ch_slug_pub:
                            increment_channel_activity(
                                state,
                                ch_slug_pub,
                                cfg=cfg,
                                published=1,
                                super_published=(1 if was_super else 0),
                            )
                    if wl_ok and wl_match:
                        send_watchlist_alert(
                            http, cand, audited, wl_match, audit_status, used_stage1, run_url, cfg
                        )
                    record_alerted(cand, audited, state)
                elif ss_ok:
                    dup_reason = find_alerted_duplicate(cand, audited, state, cfg)
                    if dup_reason:
                        increment_daily_metric(state, "rej_dup", cfg=cfg)
                        log.info(
                            "[%s] Alerta 1 fonte ignorado (duplicado de %s): %s",
                            ch_name,
                            dup_reason,
                            audited.get("produto", pid),
                        )
                        continue
                    if send_single_source_alert(
                        http, cand, audited, audit_status, used_stage1, run_url, image_cache, cfg
                    ):
                        increment_daily_metric(state, "ss_private_sent", cfg=cfg)
                        record_alerted(cand, audited, state)
                else:
                    increment_daily_metric(state, "e2_rejected", cfg=cfg)
                    increment_daily_metric(state, classify_rejection_reason(audited), cfg=cfg)
                    record_recent_rejection(
                        state,
                        ch_name,
                        pid,
                        audited,
                        "2.ª auditoria",
                        cand.get("final_url") or cand["post"].get("tg_url", ""),
                    )
                    log.info(
                        "[%s] Rejeitado na 2.ª auditoria (%s): %s — %s",
                        ch_name,
                        audited.get("confianca", "?"),
                        audited.get("produto", cand["stage1_verdict"].get("produto", "?")),
                        audited.get("justificacao", ""),
                    )
            elif hit_time_budget:
                pending_verify[pid] = cand
                log.warning(
                    "[%s] Adiado por limite de tempo da execução (sem gastar tentativa): %s",
                    ch_name,
                    cand["stage1_verdict"].get("produto", "?"),
                )
            elif is_transient and cand.get("retries", 0) < max_verify_retries:
                cand["retries"] = cand.get("retries", 0) + 1
                pending_verify[pid] = cand
                log.warning(
                    "[%s] Adiado sem alerta (tentativa %d/%d): %s — %s",
                    ch_name,
                    cand["retries"],
                    max_verify_retries,
                    cand["stage1_verdict"].get("produto", "?"),
                    audit_status,
                )
            else:
                pending_verify.pop(pid, None)
                log.warning(
                    "[%s] Descartado sem alerta após falha do pool: %s — %s",
                    ch_name,
                    cand["stage1_verdict"].get("produto", "?"),
                    audit_status,
                )

        if hit_time_budget:
            remaining_after = group[start + max_verify_batch :]
            for rc in remaining_after:
                pending_verify[rc["post"]["id"]] = rc
            if remaining_after:
                log.warning(
                    "Restantes %d candidato(s) mantidos na fila para a próxima execução.",
                    len(remaining_after),
                )
            break


def find_cheaper_same_product_offers(
    verdict: dict | None,
    enriched_results: list[dict] | None,
    promo_eur: float,
    is_amazon_deal: bool = False,
    max_items: int = 2,
) -> list[dict]:
    if not isinstance(verdict, dict) or promo_eur <= 0 or max_items <= 0:
        return []
    raw_prices = verdict.get("precos_mercado_encontrados")
    if not isinstance(raw_prices, list) or not raw_prices:
        return []

    enriched = enriched_results if isinstance(enriched_results, list) else []

    def _match_url_for_store(norm_store: str) -> str:
        toks = [t for t in norm_store.split() if len(t) >= 3]
        for r in enriched:
            if not isinstance(r, dict):
                continue
            raw_href = str(r.get("href") or "").strip()
            url = unwrap_direct_store_url(raw_href)
            if not _valid_http_url(url) or is_search_engine_url(url) or is_image_url(url):
                continue
            is_cat_m, pdp_m = _url_product_page_signals(url)
            if is_cat_m or pdp_m <= 0:
                continue
            shop_store = normalize_store_name(str(r.get("shopping_store") or ""))
            if shop_store and (shop_store == norm_store or norm_store in shop_store or shop_store in norm_store):
                return url
            host_norm = normalize_store_name(urlparse(url).netloc.removeprefix("www."))
            if host_norm and (host_norm == norm_store or norm_store in host_norm or (toks and all(t in host_norm for t in toks))):
                return url
        return ""

    by_store: dict[str, dict] = {}
    for item in raw_prices:
        if not isinstance(item, dict):
            continue
        raw_store = str(item.get("loja") or "").strip()
        norm_store = normalize_store_name(raw_store)
        price = round(to_float(item.get("preco_eur"), 0.0), 2)
        if is_invalid_market_store_name(norm_store):
            continue
        if is_amazon_history_store_name(norm_store):
            continue
        if is_amazon_deal and is_plain_amazon_store_name(norm_store):
            continue
        if any(bad in norm_store for bad in SHOPPING_EXCLUDED_STORES):
            continue
        if not (0.5 <= price < promo_eur):
            continue
        savings = round(promo_eur - price, 2)
        if price > promo_eur * 0.97 or (savings < 0.50 and price > promo_eur * 0.95):
            continue
        prev = by_store.get(norm_store)
        if prev is None or price < prev["price_eur"]:
            by_store[norm_store] = {
                "store": truncate_utf16(raw_store, 40),
                "price_eur": price,
                "savings_eur": savings,
                "url": _match_url_for_store(norm_store),
            }

    return sorted(by_store.values(), key=lambda x: x["price_eur"])[:max_items]


def _call_fast_json_llm(
    client: genai.Client,
    http: httpx.Client,
    prompt: str,
    stage1_models: list[str],
    fallback_verifiers: list[str],
    state: dict,
    cfg: dict,
    disabled_stage1: set[str],
    disabled_verifiers: set[str],
    image_bytes: bytes | None = None,
    prefer_vision: bool = False,
) -> tuple[dict | None, str]:
    usage = state.setdefault("verifier_usage", {})
    exhausted = state.setdefault("exhausted_models", {})
    fallback_set = set(fallback_verifiers)
    priority_v, standard_v, fb_cfg = get_verifier_pools(cfg)
    # Follow exact configured quality hierarchy: priority -> standard -> fallback
    ordered_pool = list(
        dict.fromkeys(
            list(priority_v) + list(standard_v) + list(fallback_verifiers) + list(fb_cfg)
        )
    )
    ext_candidates = sorted(
        (m for m in ordered_pool if is_external_llm_model(m)),
        key=lambda m: 1 if is_external_vision_model(m, cfg) else 0,
    )

    def _try_external() -> tuple[dict | None, str]:
        for model_name in ext_candidates:
            if not has_external_llm_key(model_name):
                continue
            if model_name in disabled_verifiers:
                continue
            m_day_start = get_model_day_start_ts(model_name)
            if is_model_blocked(exhausted, model_name):
                continue
            ts_list = [t for t in usage.get(model_name, []) if to_float(t, 0.0) >= m_day_start]
            usage[model_name] = ts_list
            cap = get_verifier_model_cap(model_name, fallback_set, cfg)
            ext_prov = get_external_llm_provider(model_name)
            if ext_prov and EXTERNAL_LLM_PROVIDERS[ext_prov].get("shared_cap"):
                if cap > 0 and get_provider_daily_usage_count(usage, ext_prov) >= cap:
                    continue
            if cap > 0 and len(ts_list) >= cap:
                continue
            ts_list.append(time.time())
            raw_text, _status, err_kind = _call_openai_compat_verifier_text(
                http, prompt, model_name, "LOW", state=state, cfg=cfg
            )
            if err_kind == "ok":
                parsed = parse_json_response(raw_text)
                if parsed:
                    return parsed, model_name
                ts_list.pop()
                disabled_verifiers.add(model_name)
                continue
            if err_kind in ("bad_model", "daily_exhausted", "quota_blocked", "server_unavailable", "transient", "invalid_output", "time_budget"):
                ts_list.pop()
            if err_kind == "daily_exhausted" and not is_model_blocked(exhausted, model_name):
                record_model_quota_block(state, model_name, "rpd")
            if err_kind in ("bad_model", "daily_exhausted", "quota_blocked", "server_unavailable", "transient", "invalid_output"):
                disabled_verifiers.add(model_name)
        return None, ""

    def _try_gemini() -> tuple[dict | None, str]:
        contents: list = [prompt]
        if image_bytes:
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
        for model_name in stage1_models:
            if model_name in disabled_stage1:
                continue
            if is_model_blocked(exhausted, model_name):
                continue
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(temperature=0.2),
                )
                parsed = parse_json_response((response.text or "").strip())
                if parsed:
                    return parsed, model_name
            except genai_errors.APIError as exc:
                if exc.code in (400, 404):
                    disabled_stage1.add(model_name)
                elif exc.code == 429 or "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                    q_kind, q_wait_s, q_detail = classify_gemini_429(exc, cfg)
                    log.warning(
                        "Limite 429 (%s) em %s (alternativas). Detalhe API: %s",
                        q_kind,
                        model_name,
                        q_detail,
                    )
                    if q_kind in ("rpd", "tpd", "cooldown"):
                        record_model_quota_block(state, model_name, q_kind, wait_s=q_wait_s, detail=q_detail)
                    disabled_stage1.add(model_name)
                elif exc.code in (500, 502, 503, 504):
                    disabled_stage1.add(model_name)
            except Exception as exc:
                log.warning("Erro ao gerar alternativas com %s: %s", model_name, exc)
        return None, ""

    if prefer_vision and image_bytes:
        parsed, m = _try_gemini()
        if parsed:
            return parsed, m
        return _try_external()

    parsed, m = _try_external()
    if parsed:
        return parsed, m
    return _try_gemini()


URL_LOCALE_SEGMENTS = frozenset(
    {
        "pt", "es", "en", "eu", "fr", "de", "it", "nl", "uk", "gb",
        "pt-pt", "es-es", "en-gb", "en-eu", "en-pt", "pt-br", "en-us",
    }
)
URL_LISTING_SEGMENTS = frozenset(
    {
        "c", "cat", "category", "categories", "categoria", "categorias",
        "collection", "collections", "colecao", "colecoes", "coleccion", "colecciones",
        "linha", "linhas", "linea", "lineas", "gama", "gamas", "serie", "series",
        "secao", "seccao", "seccion", "filter", "filters", "filtros",
        "search", "searchresult", "pesquisa", "buscar", "busqueda", "find",
        "s", "b", "w", "v", "tag", "tags", "brand", "brands", "marca", "marcas",
        "fabricante", "fabricantes", "manufacturer", "manufacturers", "marque", "marques",
        "departamento", "department", "departments", "browse", "catalog", "catalogo",
        "deals", "deal", "oportunidades", "campanha", "campanhas", "campana", "campanas",
        "black-friday", "cyber-monday",
        "outlet", "saldos", "sale", "sales", "promocoes", "promociones", "ofertas",
        "novidades", "novedades", "new-arrivals", "best-sellers", "bestsellers",
        "top-vendas", "mais-vendidos", "destaques",
        "all", "todos", "tudo", "shop", "store", "loja", "tienda",
        "online-shop", "onlineshop", "eshop", "e-shop", "webshop",
        "catalogue", "katalog", "merchandising", "univers", "universe",
        "licencias", "licenses", "content", "pages", "page",
        "blog", "blogs", "news", "noticias", "noticia", "artigo", "artigos",
        "article", "articles", "guide", "guides", "guia", "guias",
        "review", "reviews", "files", "record", "records",
    }
)
URL_TAXONOMY_WORDS = frozenset(
    {
        "kids", "kid", "crianca", "criancas", "nino", "ninos", "nina", "ninas",
        "infantil", "junior", "jr", "youth", "teen", "men", "mens", "man",
        "homem", "hombre", "hombres", "women", "womens", "woman", "mulher",
        "mujer", "mujeres", "boy", "boys", "girl", "girls", "unisex",
        "bebe", "bebes", "baby", "adulto", "adultos", "toddlers", "toddler",
        "footwear", "shoes", "shoe", "trainers", "trainer", "sneakers", "sneaker",
        "boots", "boot", "sandals", "sapatilhas", "sapatilha", "tenis", "calcado",
        "calzado", "zapatillas", "zapatos", "botas", "chinelos", "sandalias",
        "clothing", "clothes", "apparel", "ropa", "roupa", "vestuario",
        "lingerie", "lenceria", "soutien", "soutiens", "sujetador", "sujetadores",
        "cuecas", "bragas", "bra", "bras", "underwear", "intimates", "corseteria",
        "pijamas", "meias", "calcetines",
        "jackets", "jacket", "coats", "coat", "casacos", "casaco", "abrigos",
        "tshirts", "tshirt", "shirts", "shirt", "camisolas", "camisetas",
        "calcas", "pantalones", "pants", "trousers", "shorts", "hoodies",
        "accessories", "acessorios", "accesorios", "bags", "mochilas",
        "sport", "sports", "desporto", "deporte", "deportes", "running",
        "training", "fitness", "football", "futebol", "futbol", "basketball",
        "outdoor", "hiking", "trail", "cycling", "ciclismo", "natacao", "swimming",
        "casa", "home", "hogar", "cozinha", "cocina", "kitchen",
        "frigideiras", "sartenes", "panelas", "tachos", "cookware",
        "eletrodomesticos", "electrodomesticos", "appliances", "aspiradores",
        "tecnologia", "tech", "informatica", "electronics", "eletronica",
        "perifericos", "componentes", "ratos", "teclados", "monitores", "gaming",
        "audio", "tv", "smartphones", "telemoveis", "moviles", "portateis", "portatiles",
        "auriculares", "headphones", "earbuds", "colunas", "speakers", "altavoces",
        "relogios", "relojes", "watches", "smartwatches",
        "brinquedos", "toys", "juguetes", "jogos", "games", "juegos",
        "beleza", "beauty", "belleza", "saude", "salud", "health",
        "perfumes", "perfumaria", "cosmetica", "maquilhagem", "maquillaje", "higiene", "barbear", "cabelo",
        "bricolage", "bricolaje", "jardim", "jardin", "animais", "mascotas", "pets",
        "auto", "moto", "mercearia", "supermercado", "papelaria",
        "produtos", "productos", "products", "artigos", "articulos", "items",
        "todos", "tudo", "all", "os", "as", "de", "da", "do", "das", "dos",
        "para", "com", "con", "em", "en", "y", "e", "for", "and", "the", "of",
        "baratas", "baratos", "online", "portugal", "espanha", "espana", "comprar",
    }
)
URL_SEARCH_QUERY_PARAMS = frozenset(
    {
        "q", "k", "s", "query", "search", "keyword", "keywords",
        "filter", "filters", "facet", "facets", "sort", "orderby", "order", "dir",
        "page", "from", "offset", "limit",
    }
)
PDP_EXPLICIT_SEGMENTS = frozenset(
    {"dp", "p", "pd", "pr", "product", "producto", "produto", "articulo", "item", "t", "sku", "buy"}
)
ALT_GENERIC_MODEL_TOKENS = URL_TAXONOMY_WORDS | FP_STOPWORDS | frozenset(
    {"pro", "plus", "max", "mini", "lite", "air", "sport", "classic", "original", "essential", "essentials", "base", "basic", "new"}
)


def _extract_alt_product_tokens(product_name: str) -> tuple[str, set[str], set[str]]:
    norm = normalize_text(product_name or "")
    raw_tokens = [tok for tok in re.findall(r"[a-z0-9]+", norm) if len(tok) >= 2 or tok.isdigit()]
    if not raw_tokens:
        return "", set(), set()

    brand = ""
    for tok in raw_tokens:
        if len(tok) >= 2 and tok not in URL_TAXONOMY_WORDS and tok not in FP_STOPWORDS and not tok.isdigit():
            brand = tok
            break

    all_tokens = {
        tok
        for tok in raw_tokens
        if (len(tok) >= 2 or tok.isdigit()) and tok not in FP_STOPWORDS
    }
    distinctive = {
        tok
        for tok in all_tokens
        if tok != brand and tok not in ALT_GENERIC_MODEL_TOKENS
    }
    if not distinctive:
        distinctive = {tok for tok in all_tokens if tok != brand and tok not in URL_TAXONOMY_WORDS}
    return brand, all_tokens, distinctive


def _url_product_page_signals(url: str) -> tuple[bool, int]:
    """Devolve (is_category_or_listing, pdp_strength 0..3)."""
    if not _valid_http_url(url):
        return True, 0
    try:
        parsed = urlparse(url)
    except Exception:
        return True, 0

    host = parsed.netloc.lower().removeprefix("www.")
    raw_path_low = parsed.path.lower()
    if raw_path_low.endswith(SKIP_PRICE_EXTS):
        return True, 0

    raw_segs = [unquote(s).strip() for s in parsed.path.split("/") if s.strip()]
    segs_low = [s.lower() for s in raw_segs]

    # Strip leading locale segments (e.g. /en/kids, /pt/en/pd/...)
    idx = 0
    while idx < len(segs_low) and segs_low[idx] in URL_LOCALE_SEGMENTS:
        idx += 1
    segs = segs_low[idx:]
    if not segs:
        return True, 0

    path_low = "/" + "/".join(segs)
    leaf = segs[-1]
    leaf_base = re.sub(r"\.(?:html?|php|aspx?)$", "", leaf)
    qs = parse_qs(parsed.query)
    has_search_param = any(k.lower() in URL_SEARCH_QUERY_PARAMS for k in qs)
    leaf_words = [w for w in re.findall(r"[a-z0-9]+", normalize_text(leaf_base)) if w]
    non_tax_leaf = [w for w in leaf_words if w not in URL_TAXONOMY_WORDS and w not in URL_LOCALE_SEGMENTS]

    # Hard store-specific rules for major retailers with strict PDP URL structures
    if host.startswith("decathlon."):
        if "/p/" in path_low or re.search(r"r-p-[a-z0-9]+", path_low):
            return False, 3
        return True, 0
    if host.startswith("ikea.") or host.endswith(".ikea.com"):
        if "/p/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("worten."):
        if re.search(r"(?:-\d{5,}|mrkean-\d+)$", leaf_base):
            return False, 3
        return True, 0
    if host.startswith("fnac."):
        if re.search(r"/a\d{5,}(?:/|$)", path_low):
            return False, 3
        return True, 0
    if host.startswith("leroymerlin."):
        if re.search(r"-\d{5,}\.html$", leaf) or "/p/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("1001hobbies.") or host.startswith("1001modelkits."):
        if len(segs) >= 2 and leaf.endswith(".html") and re.match(r"^\d{4,}-", leaf_base):
            return False, 3
        return True, 0
    if host.startswith("elcorteingles."):
        if re.search(r"/(?:a\d{6,}|mp_\d+|\d{8,})", path_low):
            return False, 3
        return True, 0
    if host.startswith("sprintersports."):
        if "/p/" in path_low or re.search(r"(?:-mk\d+|-\d{5,})$", leaf_base):
            return False, 3
        return True, 0
    if host.startswith("continente."):
        if "/produto/" in path_low or re.search(r"-\d{5,}\.html$", leaf):
            return False, 3
        return True, 0
    if host.startswith("radiopopular."):
        if "/produto/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("joguiba."):
        if "/p/" in path_low:
            return False, 3
        return True, 0
    if host == "triumph.com" or host.endswith(".triumph.com"):
        if re.search(r"/\d{6,}\.html$", path_low) or "/p/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("zalando.") or ".zalando." in host:
        if leaf.endswith(".html") and re.search(r"-[a-z0-9]*\d[a-z0-9]*(?:-[a-z0-9]{2,4})?$", leaf_base):
            return False, 3
        return True, 0
    if host == "kuantokusta.pt" or host.endswith(".kuantokusta.pt"):
        if re.search(r"/p/\d+", path_low):
            return False, 3
        return True, 0
    if host.startswith("idealo.") or ".idealo." in host:
        if re.search(r"/(?:precios|pro|preisvergleich/offersofproduct)/\d+", path_low):
            return False, 3
        return True, 0
    if host.startswith("mediamarkt."):
        if "/product/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("aboutyou."):
        if "/p/" in path_low:
            return False, 3
        return True, 0
    if host == "asos.com" or host.endswith(".asos.com"):
        if re.search(r"/prd/\d+", path_low):
            return False, 3
        return True, 0
    if host == "tradeinn.com" or host.endswith(".tradeinn.com"):
        if re.search(r"/\d{5,}/p(?:/|$)", path_low):
            return False, 3
        return True, 0
    if host.startswith("sephora.") or host.startswith("douglas."):
        if "/p/" in path_low:
            return False, 3
        return True, 0
    if host.startswith("notino."):
        if re.search(r"(?:^|/)p-\d+(?:/|$)", path_low) or re.search(r"-\d{5,}$", leaf_base):
            return False, 3
        return True, 0
    if host == "pcdiga.com" or host.endswith(".pcdiga.com"):
        if len(segs) == 1 and re.search(r"\d", leaf_base) and len(leaf_base.split("-")) >= 3:
            return False, 3
        return True, 0
    if host.startswith("pccomponentes."):
        if (
            len(segs) == 1
            and not has_search_param
            and leaf not in URL_LISTING_SEGMENTS
            and len(leaf_words) >= 3
            and len(non_tax_leaf) >= 2
        ):
            return False, 2
        return True, 0
    if host.startswith("bricodepot."):
        if any(seg in ("v", "c", "cat", "categorias") for seg in segs):
            return True, 0

    # Faceted filter URLs (e.g. deporvillage /black-friday:neutro:alforjas:...) or editorial/blog paths
    if any(":" in seg and seg.count(":") >= 2 for seg in segs):
        return True, 0
    if any(seg in ("blog", "blogs", "news", "noticias", "noticia", "artigo", "artigos", "article", "articles", "guide", "guides", "guia", "guias", "review", "reviews") for seg in segs):
        return True, 0

    # Explicit unmistakable PDP path segments (evaluated before listing segments to allow Shopify /collections/x/products/y)
    pdp_strength = 0
    if extract_asin(url) or "/dp/" in path_low or "/gp/product/" in path_low:
        pdp_strength = 3
    elif any(seg in PDP_EXPLICIT_SEGMENTS for seg in segs[:-1]):
        pdp_strength = 3
    elif len(segs) >= 2 and segs[-2] == "products" and len(leaf_words) >= 2 and non_tax_leaf:
        pdp_strength = 3
    elif len(segs) >= 2 and leaf == "p" and re.match(r"^\d{5,}$", segs[-2]):
        pdp_strength = 3

    # Explicit listing / search / category paths MUST be blocked before generic .html / numeric-id heuristics
    if pdp_strength < 3:
        if any(seg in URL_LISTING_SEGMENTS for seg in segs):
            return True, 0
        if has_search_param:
            return True, 0
        # Pagination query params (e.g. ?from=200&size=40)
        if "size" in {k.lower() for k in qs} and any(k.lower() in ("from", "page", "start", "offset") for k in qs):
            return True, 0

    # Generic strong PDP markers (only after explicit category/search segments have been ruled out)
    if pdp_strength == 0:
        if re.match(r"^a\d{5,}$", leaf_base):  # Fnac /a12345678
            pdp_strength = 3
        elif re.search(r"/a\d{6,}(?:/|$)", path_low):  # El Corte Ingles /A12345678
            pdp_strength = 3
        elif re.search(r"(?:-p-\d+|mrkean-\d+|r-p-[a-z0-9]+|-\d{5,})$", leaf_base):
            pdp_strength = 3
        elif re.match(r"^\d{5,}$", leaf_base) or re.match(r"^[a-z]{1,4}\d{4,}[a-z0-9-]*$", leaf_base):
            pdp_strength = 3
        elif leaf.endswith(".html") and (
            re.search(r"\d", leaf_base) or len([w for w in re.split(r"[-_]+", leaf_base) if w]) >= 3
        ):
            pdp_strength = 3

    # Additional listing heuristics when no strong PDP signal exists
    if pdp_strength < 3:
        # PrestaShop category/brand URL: single segment like /748-chupa-chups or /23006-masters-of-the-universe (no .html/.htm, pure alpha slug)
        if len(segs) == 1 and not leaf.endswith((".html", ".htm")) and re.match(r"^\d{1,6}-[a-z][a-z-]+$", leaf_base):
            return True, 0
        # Brand + brand-category URL (e.g. /under-armour/under-armour-accessories)
        if len(segs) >= 2:
            parent_words = set(re.findall(r"[a-z0-9]+", normalize_text(segs[-2])))
            novel_leaf = [
                w
                for w in leaf_words
                if w not in parent_words and w not in URL_TAXONOMY_WORDS and w not in URL_LOCALE_SEGMENTS
            ]
            if parent_words and not novel_leaf:
                return True, 0
        if segs[0] in ("produtos", "productos", "products") and len(segs) >= 2:
            # e.g. /produtos/cozinha/frigideiras -> category unless leaf is a rich product slug
            if len(leaf_words) < 3 or not non_tax_leaf:
                return True, 0

    # Check if every token across all segments is generic taxonomy (e.g. /kids/footwear/trainers, /en/kids)
    all_path_words: list[str] = []
    for seg in segs:
        seg_clean = re.sub(r"\.(?:html?|php|aspx?)$", "", seg)
        all_path_words.extend(w for w in re.findall(r"[a-z0-9]+", normalize_text(seg_clean)) if w)

    non_tax_words = [
        w for w in all_path_words if w not in URL_TAXONOMY_WORDS and w not in URL_LOCALE_SEGMENTS
    ]
    if pdp_strength < 3 and not non_tax_words:
        return True, 0

    if pdp_strength == 0:
        # Trailing-slash short alpha-only directory paths (e.g. /amourette-charm/, /triumph-amourette-charm/) are collection pages
        if raw_path_low.endswith("/") and not re.search(r"\d", leaf_base) and len(leaf_words) <= 3:
            return True, 0
        if len(leaf_words) >= 3 and len(non_tax_leaf) >= 2:
            pdp_strength = 2
        elif len(leaf_words) >= 2 and any(any(ch.isdigit() for ch in w) for w in non_tax_leaf):
            pdp_strength = 2
        else:
            return True, 0

    return False, pdp_strength


def _alt_price_bounds(ref_price_eur: float, promo_eur: float = 0.0) -> tuple[float, float] | None:
    anchor_hi = max(to_float(ref_price_eur, 0.0), to_float(promo_eur, 0.0))
    pos = [p for p in (to_float(ref_price_eur, 0.0), to_float(promo_eur, 0.0)) if p > 0]
    if not pos or anchor_hi <= 0:
        return None
    anchor_lo = min(pos)
    if anchor_hi < 10.0:
        return 1.0, max(30.0, round(anchor_hi * 4.0, 2))
    low_b = max(3.5, round(anchor_lo * 0.30, 2))
    high_b = max(round(anchor_hi * 2.5, 2), round(anchor_hi + 25.0, 2))
    return low_b, high_b


def _evaluate_alternative_candidates(
    http: httpx.Client,
    raw_results: list[dict],
    product_name: str,
    ref_price_eur: float = 0.0,
    provider_state: dict | None = None,
    state: dict | None = None,
    cfg: dict | None = None,
    search_meta: dict | None = None,
    promo_eur: float = 0.0,
) -> tuple[list[tuple], list[tuple]]:
    """Filtra resultados mantendo APENAS páginas de produto (nunca categorias/listagens)."""
    brand, all_tokens, distinctive_tokens = _extract_alt_product_tokens(product_name)
    is_generic_fallback = product_name.lower().startswith("alternativa na categoria:")

    priced_candidates: list[tuple] = []
    unpriced_candidates: list[tuple] = []
    fetch_attempts = 0
    seen_urls: set[str] = set()

    for r in raw_results[:10]:
        if not isinstance(r, dict):
            continue
        raw_href = str(r.get("href") or "").strip()
        url = unwrap_direct_store_url(raw_href)
        if not _valid_http_url(url) or is_image_url(url) or is_search_engine_url(url) or url in seen_urls:
            continue

        parsed = urlparse(url)
        host = parsed.netloc.lower()
        dom = host.removeprefix("www.")
        if not dom or is_non_retailer_host(host):
            continue
        if is_amazon_history_domain(url):
            continue
        if host.endswith(SKIP_PRICE_TLDS):
            continue
        if any(bad in normalize_store_name(dom) for bad in SHOPPING_EXCLUDED_STORES):
            continue

        is_cat, pdp_strength = _url_product_page_signals(url)
        if is_cat or pdp_strength <= 0:
            continue

        title = str(r.get("title") or "")
        body = str(r.get("body") or "")
        path_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(unquote(parsed.path))))
        host_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(dom)))
        title_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(title)))

        path_model_hits = len(distinctive_tokens & path_tokens)
        title_model_hits = len(distinctive_tokens & title_tokens)
        brand_hit = bool(brand and (brand in path_tokens or brand in host_tokens or brand in title_tokens))

        if not is_generic_fallback and product_name:
            if distinctive_tokens:
                if path_model_hits == 0 and not (pdp_strength >= 3 and title_model_hits >= 1):
                    continue
                if pdp_strength < 3 and path_model_hits == 0:
                    continue
                if brand and not brand_hit and title_model_hits < 2 and path_model_hits < 2:
                    continue
            elif all_tokens:
                if len(all_tokens & (path_tokens | title_tokens)) < min(2, len(all_tokens)):
                    continue

        seen_urls.add(url)
        match_score = (
            path_model_hits * 4
            + title_model_hits * 2
            + (2 if brand_hit else 0)
            + pdp_strength * 2
        )

        text_blob = f"{title} {body}"
        clean_price_blob = NON_PROMO_MONEY_RE.sub(" ", INLINE_UNIT_MONEY_RE.sub(" ", text_blob))
        has_text_price = bool(PRICE_RE.search(clean_price_blob))
        page_price = r.get("page_price")
        if not page_price and not has_text_price and fetch_attempts < 3 and is_price_page_fetchable(url):
            fetch_attempts += 1
            page_price = extract_page_price(http, url)

        nums: list[float] = []
        if page_price:
            for m in PRICE_RE.findall(str(page_price)):
                val = round(to_float(m, -1.0), 2)
                if 1.0 <= val < 50000:
                    nums.append(val)
        if not nums and has_text_price:
            for m in PRICE_RE.findall(clean_price_blob):
                val = round(to_float(m, -1.0), 2)
                if 1.0 <= val < 50000:
                    nums.append(val)

        reg_prio = _url_region_priority(url)
        label = _format_store_label(url)
        bounds = _alt_price_bounds(ref_price_eur, promo_eur)
        if nums:
            plausible = nums
            if bounds is not None:
                low_b, high_b = bounds
                plausible = [n for n in nums if low_b <= n <= high_b]
                if not plausible:
                    # Reject wrong-category / extreme-outlier products (e.g. 370 EUR wetsuit for 15 EUR flip-flops)
                    continue
            chosen_price = min(plausible)
            has_jsonld = 1 if page_price else 0
            # Sort key: PT > ES/Amazon.es > other EU > non-EU, then match/PDP/JSON-LD/price
            priced_candidates.append(
                (reg_prio, -match_score, -pdp_strength, -has_jsonld, chosen_price, label, url)
            )
        else:
            unpriced_candidates.append((reg_prio, -match_score, -pdp_strength, label, url))

    if not priced_candidates and unpriced_candidates:
        unpriced_candidates.sort()
        tf_alt_urls = [
            u
            for _rp, _ms, _ps, _lbl, u in unpriced_candidates[:2]
            if is_tinyfetch_price_fetchable(u, allow_amazon=True)
        ]
        if tf_alt_urls:
            tf_prices = fetch_tinyfetch_prices(
                http=http,
                urls=tf_alt_urls,
                provider_state=provider_state,
                state=state,
                cfg=cfg,
                search_meta=search_meta,
            )
            if tf_prices:
                bounds = _alt_price_bounds(ref_price_eur, promo_eur)
                remaining_unpriced: list[tuple] = []
                for rp, neg_ms, neg_ps, lbl, u in unpriced_candidates:
                    tf_p = tf_prices.get(u) or tf_prices.get(unwrap_direct_store_url(u))
                    if tf_p:
                        tf_nums = [
                            round(to_float(m, -1.0), 2)
                            for m in PRICE_RE.findall(tf_p)
                            if 1.0 <= to_float(m, -1.0) < 50000
                        ]
                        if tf_nums:
                            plausible = tf_nums
                            if bounds is not None:
                                low_b, high_b = bounds
                                plausible = [n for n in tf_nums if low_b <= n <= high_b]
                                if not plausible:
                                    continue
                            priced_candidates.append((rp, neg_ms, neg_ps, -1, min(plausible), lbl, u))
                            continue
                    remaining_unpriced.append((rp, neg_ms, neg_ps, lbl, u))
                unpriced_candidates = remaining_unpriced

    return priced_candidates, unpriced_candidates


def _verify_alternative_price(
    http: httpx.Client,
    query: str,
    provider_state: dict,
    state: dict | None,
    cfg: dict | None,
    search_meta: dict | None,
    ref_price_eur: float = 0.0,
    product_name: str = "",
    promo_eur: float = 0.0,
) -> dict:
    clean_q = sanitize_search_query(query)
    if not clean_q:
        return {"price_eur": None, "store_label": "", "url": ""}

    cfg_d = cfg if isinstance(cfg, dict) else {}
    alt_providers = ["tinysearch", "tavily", "ddgs"]

    # Build up to 2 PT-first product-focused queries so we hit Portuguese PDPs rather than foreign domains
    queries_to_try: list[str] = []
    if product_name and not product_name.lower().startswith("alternativa na categoria:"):
        pdp_q = sanitize_search_query(f"{product_name} preço Portugal")
        if pdp_q:
            queries_to_try.append(pdp_q)
        norm_pname = normalize_text(product_name)
        if any(b in norm_pname for b in PT_OWN_STORE_BRANDS):
            second_q = sanitize_search_query(f"{product_name} Portugal pt")
        else:
            second_q = sanitize_search_query(f"{product_name} amazon.es")
        if second_q and second_q.lower() not in {q.lower() for q in queries_to_try}:
            queries_to_try.append(second_q)
    if clean_q.lower() not in {q.lower() for q in queries_to_try}:
        queries_to_try.append(clean_q)
    queries_to_try = queries_to_try[:2]

    all_priced: list[tuple] = []
    all_unpriced: list[tuple] = []
    total_calls = 0

    for provider in alt_providers:
        p_state = provider_state.setdefault(provider, {"disabled": False})
        if p_state.get("disabled"):
            continue

        cap = get_search_provider_cap(provider, cfg_d)
        if cap > 0 and provider in ("tinysearch", "tavily", "exa"):
            t_cnt, _m_cnt = get_search_usage_counts(state, provider)
            if t_cnt >= cap:
                p_state["disabled"] = True
                continue

        for q_try in queries_to_try:
            if total_calls >= 2:
                break
            total_calls += 1

            if provider == "tinysearch":
                ts_loc = str(cfg_d.get("tinysearch_location", "PT")).strip() or "PT"
                ts_lang = str(cfg_d.get("tinysearch_language", "pt")).strip() or "pt"
                results, disable, err = search_tinysearch(
                    http,
                    q_try,
                    location=ts_loc,
                    language=ts_lang,
                    purpose=(
                        f"Encontrar a página direta do produto exato '{product_name or q_try}' com preço atual em EUR "
                        "em lojas online de Portugal ou Espanha (evitar páginas de categoria ou listagens genéricas)."
                    ),
                    state=state,
                    exclude_domains=TINYSEARCH_EXCLUDE_DOMAINS,
                )
                if disable:
                    p_state["disabled"] = True
            elif provider == "tavily":
                results, disable, err = search_tavily(http, q_try, state=state)
                if disable:
                    p_state["disabled"] = True
            elif provider == "ddgs":
                results, err = search_ddgs(q_try)
            else:
                continue

            if err:
                break

            usage_tag = ""
            badge = ""
            if provider in ("tinysearch", "tavily", "exa", "ddgs"):
                t_cnt, m_cnt = increment_search_usage(state, provider)
                badge = format_provider_usage_badge(provider, t_cnt, m_cnt, cap)
                if badge:
                    usage_tag = f" [{badge}]"

            if isinstance(search_meta, dict):
                if provider not in search_meta.setdefault("sources", []):
                    search_meta["sources"].append(provider)
                if badge:
                    search_meta.setdefault("source_usage", {})[provider] = badge

            if not results:
                log.info("[Manual] Pesquisa alternativa [%s] '%s' -> 0 resultados%s", provider, q_try, usage_tag)
                continue

            priced_c, unpriced_c = _evaluate_alternative_candidates(
                http=http,
                raw_results=results,
                product_name=product_name,
                ref_price_eur=ref_price_eur,
                provider_state=provider_state,
                state=state,
                cfg=cfg,
                search_meta=search_meta,
                promo_eur=promo_eur,
            )
            log.info(
                "[Manual] Pesquisa alternativa [%s] '%s' -> %d resultado(s) (%d PDP com preço, %d PDP sem preço)%s",
                provider,
                q_try,
                len(results),
                len(priced_c),
                len(unpriced_c),
                usage_tag,
            )
            all_priced.extend(priced_c)
            all_unpriced.extend(unpriced_c)
            if any(c[0] == 0 for c in all_priced):
                break

        if any(c[0] == 0 for c in all_priced) or total_calls >= 2:
            break

    bounds = _alt_price_bounds(ref_price_eur, promo_eur)

    def _in_bounds(p_val) -> bool:
        if p_val is None or bounds is None:
            return True
        return bounds[0] <= float(p_val) <= bounds[1]

    if all_priced:
        all_priced.sort()
        reg_p, _ms, _ps, _jl, price_val, label, url = all_priced[0]
        if reg_p > 0:
            loc_url, loc_price = _try_localize_pt_url(http, url, price_val)
            if loc_url != url and _in_bounds(loc_price):
                url = loc_url
                label = _format_store_label(loc_url)
                price_val = loc_price
        return {"price_eur": price_val, "store_label": label, "url": url}

    if all_unpriced:
        all_unpriced.sort()
        reg_p, _ms, _ps, label, url = all_unpriced[0]
        price_val = None
        if reg_p > 0:
            loc_url, loc_price = _try_localize_pt_url(http, url, None)
            if loc_url != url:
                url = loc_url
                label = _format_store_label(loc_url)
                price_val = loc_price if _in_bounds(loc_price) else None
        return {"price_eur": price_val, "store_label": label, "url": url}

    return {"price_eur": None, "store_label": "", "url": ""}


def _parse_vinted_money(val) -> tuple[float, str]:
    if isinstance(val, dict):
        amt = round(to_float(val.get("amount"), 0.0), 2)
        curr = str(val.get("currency_code") or val.get("currency") or "").strip().upper()
        return amt, curr
    if isinstance(val, (int, float)):
        return round(float(val), 2), ""
    if isinstance(val, str) and val.strip():
        s = val.strip()
        curr = "EUR" if ("€" in s or "eur" in s.lower()) else ""
        return round(to_float(s, 0.0), 2), curr
    return 0.0, ""


VINTED_QUERY_FILLER_WORDS = frozenset(
    {"comprar", "preco", "precio", "portugal", "espanha", "espana", "vinted", "usado", "usada", "novo", "nova"}
)
VINTED_PHRASE_TYPE_RULES: tuple[tuple[str, str], ...] = (
    (r"\bpantalon(?:es)?\s+cortos?\b", "shorts"),
    (r"\bpantalon\s+court\b", "shorts"),
    (r"\bcal[çc][õo]es?\s+de\s+banho\b", "shorts"),
    (r"\bt\s*[-\s]?shirts?\b", "tshirt"),
    (r"\bsweat\s*[-\s]?shirts?\b", "sweatshirt"),
    (r"\bfato\s+de\s+treino\b", "tracksuit"),
    (r"\bchandal\s+completo\b", "tracksuit"),
    (r"\bensemble\s+surv[êe]tement\b", "tracksuit"),
    (r"\bsurv[êe]tement\s+complet\b", "tracksuit"),
    (r"\bporta\s*[-\s]?cart[õo]es\b", "bag"),
    (r"\bporte\s*[-\s]?cartes\b", "bag"),
    (r"\bcard\s*holder\b", "bag"),
    (r"\bsleeve\s+socks?\b", "socks"),
)
VINTED_TYPE_TOKEN_MAP: dict[str, frozenset[str]] = {
    "pants": frozenset(
        {
            "calca", "calcas", "pantalon", "pantalones", "pantalons", "pantaloni",
            "pants", "pant", "trousers", "trouser", "jogger", "joggers", "jogging",
            "sweatpants", "trackpants", "jeans", "vaqueros", "chino", "chinos",
            "leggings", "legging", "mallas", "hose", "hosen", "trainingshose",
            "jogginghose", "bas", "bottoms",
        }
    ),
    "shorts": frozenset(
        {
            "calcao", "calcoes", "short", "shorts", "bermuda", "bermudas", "cuissard",
        }
    ),
    "tshirt": frozenset(
        {
            "tshirt", "tshirts", "camiseta", "camisetas", "tee", "maillot", "maillots",
            "jersey", "jerseys", "polo", "polos", "camisa", "camisas", "chemise",
            "shirt", "shirts", "maglietta", "trikot", "haut",
        }
    ),
    "sweatshirt": frozenset(
        {
            "sweat", "sweats", "sweatshirt", "sweatshirts", "hoodie", "hoodies",
            "sudadera", "sudaderas", "pull", "pullover", "felpa", "sweater",
            "fleece", "polar", "cardigan", "zippe", "zippee", "halfzip",
        }
    ),
    "jacket": frozenset(
        {
            "casaco", "casacos", "chaqueta", "chaquetas", "cazadora", "veste", "vestes",
            "blouson", "jacket", "jackets", "parka", "anorak", "impermeavel",
            "cortaviento", "cortavientos", "windbreaker", "abrigo", "manteau",
            "coat", "giacca", "jacke", "colete", "chaleco", "gilet", "vest", "doudoune",
        }
    ),
    "socks": frozenset(
        {
            "meia", "meias", "meiao", "meioes", "calcetin", "calcetines", "chaussette",
            "chaussettes", "sock", "socks", "calzini", "socken", "stutzen",
        }
    ),
    "shoes": frozenset(
        {
            "sapatilha", "sapatilhas", "tenis", "zapatilla", "zapatillas", "baskets",
            "basket", "sneakers", "sneaker", "shoes", "shoe", "chaussures", "scarpe",
            "bota", "botas", "boots", "boot", "chuteiras", "crampons", "chinelo",
            "chinelos", "sandalia", "sandalias", "chanclas", "slides", "claquettes",
            "schuhe",
        }
    ),
    "bag": frozenset(
        {
            "mochila", "mochilas", "sac", "sacs", "bolsa", "bolsas", "bolso", "bolsos",
            "mala", "maleta", "backpack", "bag", "bags", "duffle", "trolley",
            "carteira", "cartera", "portefeuille", "wallet", "riñonera", "banane",
        }
    ),
    "underwear": frozenset(
        {
            "boxer", "boxers", "cueca", "cuecas", "calzoncillo", "calzoncillos",
            "slip", "slips", "soutien", "sujetador", "bra", "calecon",
        }
    ),
    "dress_skirt": frozenset(
        {
            "vestido", "vestidos", "robe", "robes", "dress", "saia", "saias",
            "falda", "jupe", "skirt",
        }
    ),
    "cap_hat": frozenset(
        {
            "bone", "bones", "gorra", "gorras", "casquette", "cap", "gorro",
            "beanie", "bonnet", "chapeu", "sombrero", "hat",
        }
    ),
    "ball": frozenset({"bola", "bolas", "balon", "ballon", "ball"}),
    "tracksuit": frozenset({"chandal", "survetement", "tracksuit", "tuta", "conjunto"}),
}
VINTED_APPAREL_STRICT_TYPES = frozenset(
    {"pants", "shorts", "tshirt", "sweatshirt", "jacket", "socks", "underwear", "dress_skirt", "cap_hat", "tracksuit"}
)
VINTED_TYPE_QUERY_SUFFIXES: dict[str, tuple[str, ...]] = {
    "pants": ("pantalon", "calças"),
    "shorts": ("short", "calções"),
    "tshirt": ("t-shirt", "camiseta"),
    "sweatshirt": ("sweat", "sudadera"),
    "jacket": ("veste", "chaqueta"),
    "socks": ("chaussettes", "calcetines"),
    "underwear": ("boxer",),
    "dress_skirt": ("robe", "vestido"),
    "cap_hat": ("casquette", "gorra"),
    "tracksuit": ("survetement", "chandal"),
}
VINTED_ALL_TYPE_WORDS = frozenset().union(*VINTED_TYPE_TOKEN_MAP.values()) | frozenset(
    {"corto", "cortos", "court", "sleeve", "camisola", "camisolas", "fato", "treino", "conjunto"}
)
VINTED_KIDS_AUDIENCE_RE = re.compile(
    r"\b(?:crian[çc]as?|infantil|junior|jr\.?|kids?|ni[ñn][oa]s?|enfants?|gar[çc]ons?|"
    r"filles?|beb[ée]s?|baby|toddler|youth|menin[oa]s?|boys?|girls?|kinder|"
    r"bambin[oa]s?|ragazz[oa]|jungen|m[äa]dchen)\b",
    re.IGNORECASE,
)
VINTED_KIDS_SIZE_RE = re.compile(
    r"\b(?:"
    r"\d{1,2}\s*(?:[-/aà]\s*\d{1,2}\s*)?(?:ans|anos|a[ñn]os|years?|yrs|mois|meses|months?)|"
    r"\d{1,2}\s*[-–]\s*\d{1,2}\s*y|"
    r"(?:[2-9]|1[0-6])\s*y|"
    r"(?:86|92|98|104|110|116|122|128|134|140|146|152|158|164|170|176)\s*(?:cm|/(?:92|98|104|110|116|122|128|134|140|146|152|158|164|170|176))"
    r")\b",
    re.IGNORECASE,
)
VINTED_MEN_AUDIENCE_RE = re.compile(
    r"\b(?:homem|homens|hombre|hombres|homme|hommes|masculin[oa]s?|men|mens|man|uomo|herren)\b",
    re.IGNORECASE,
)
VINTED_WOMEN_AUDIENCE_RE = re.compile(
    r"\b(?:mulher|mulheres|mujer|mujeres|femme|femmes|feminin[oa]s?|women|womens|woman|donna|damen|senhora)\b",
    re.IGNORECASE,
)
VINTED_UNISEX_AUDIENCE_RE = re.compile(r"\b(?:unisex|unissexo?)\b", re.IGNORECASE)


def _detect_vinted_item_types(text: str) -> set[str]:
    norm = normalize_text(text or "")
    if not norm:
        return set()
    found: set[str] = set()
    cleaned = norm
    for pat, tname in VINTED_PHRASE_TYPE_RULES:
        if re.search(pat, cleaned, re.IGNORECASE):
            found.add(tname)
            cleaned = re.sub(pat, " ", cleaned, flags=re.IGNORECASE)

    tokens = set(re.findall(r"[a-z0-9]+", cleaned))
    for tname, vocab in VINTED_TYPE_TOKEN_MAP.items():
        if tokens & vocab:
            found.add(tname)

    # Disambiguate "pantalon survêtement" / "calças fato de treino" -> pants (not full tracksuit)
    if "pants" in found and "tracksuit" in found:
        if not re.search(r"\b(?:conjunto|ensemble|complet[oa]?|set)\b", norm):
            found.discard("tracksuit")
    # Disambiguate "short" + "pantalon" (e.g. "pantalon short") -> shorts
    if "shorts" in found and "pants" in found and re.search(r"\b(?:short|corto|court|bermuda)\b", norm):
        found.discard("pants")
    return found


def _detect_vinted_target_type(product_label: str, identified_item: str = "") -> str:
    # Prefer the most specific type found in product_label first, then identified_item
    priority = (
        "shorts",
        "pants",
        "socks",
        "tshirt",
        "sweatshirt",
        "jacket",
        "shoes",
        "bag",
        "underwear",
        "dress_skirt",
        "cap_hat",
        "tracksuit",
        "ball",
    )
    for txt in (product_label, identified_item):
        types_found = _detect_vinted_item_types(txt)
        for t in priority:
            if t in types_found:
                return t
    return ""


def _detect_vinted_audience(text: str) -> dict[str, bool]:
    raw = str(text or "")
    is_kids = bool(VINTED_KIDS_AUDIENCE_RE.search(raw) or VINTED_KIDS_SIZE_RE.search(raw))
    is_unisex = bool(VINTED_UNISEX_AUDIENCE_RE.search(raw))
    is_men = bool(VINTED_MEN_AUDIENCE_RE.search(raw)) and not is_unisex
    is_women = bool(VINTED_WOMEN_AUDIENCE_RE.search(raw)) and not is_unisex
    if is_men and is_women:
        is_men = False
        is_women = False
    return {
        "kids": is_kids,
        "men": is_men and not is_kids,
        "women": is_women and not is_kids,
    }


def _strip_vinted_type_words(query: str) -> str:
    words = [w for w in str(query or "").split() if w]
    kept = [
        w
        for w in words
        if normalize_text(w).strip(".-+/'") not in VINTED_ALL_TYPE_WORDS
        and not VINTED_MEN_AUDIENCE_RE.fullmatch(w)
        and not VINTED_WOMEN_AUDIENCE_RE.fullmatch(w)
    ]
    return " ".join(kept).strip()


def _build_vinted_search_query(product_label: str) -> str:
    cleaned = str(product_label or "").strip()
    if not cleaned:
        return ""
    for _ in range(2):
        cleaned = REVIEW_QTY_SUFFIX_RE.sub("", cleaned).strip(" ,;-–—()")
    words = _clean_query_line(cleaned)
    if not words:
        words = [w for w in re.sub(r"[^\w\s\-'.+/]", " ", cleaned).split() if w]
    words = [w for w in words if normalize_text(w) not in VINTED_QUERY_FILLER_WORDS]
    if len(words) < 2:
        return ""
    return " ".join(words[:6]).strip()


def _build_vinted_keywords_and_core(
    preferred_queries: str | list[str] | tuple[str, ...],
    product_label: str,
    target_type: str,
) -> tuple[list[str], str]:
    raw_list: list[str] = []
    if isinstance(preferred_queries, (list, tuple)):
        for q in preferred_queries:
            cleaned = _build_vinted_search_query(str(q or ""))
            if cleaned and cleaned.lower() not in {x.lower() for x in raw_list}:
                raw_list.append(cleaned)
    elif isinstance(preferred_queries, str) and preferred_queries.strip():
        cleaned = _build_vinted_search_query(preferred_queries)
        if cleaned:
            raw_list.append(cleaned)

    if not raw_list:
        fb = _build_vinted_search_query(product_label)
        if fb:
            raw_list.append(fb)
    if not raw_list:
        return [], ""

    primary_q = raw_list[0]
    core_q = _strip_vinted_type_words(primary_q)
    if len(core_q.split()) < 2:
        core_q = primary_q

    if target_type in VINTED_APPAREL_STRICT_TYPES:
        suffixes = VINTED_TYPE_QUERY_SUFFIXES.get(target_type, ())
        keywords: list[str] = []
        base_for_kw = core_q if len(core_q.split()) >= 2 else primary_q
        for q in raw_list[:2]:
            if _detect_vinted_item_types(q) & {target_type}:
                if q.lower() not in {k.lower() for k in keywords}:
                    keywords.append(q)
        for suf in suffixes[:2]:
            if len(keywords) >= 2:
                break
            kw = f"{base_for_kw} {suf}".strip()
            if kw.lower() not in {k.lower() for k in keywords}:
                keywords.append(kw)
        if keywords:
            return keywords[:2], core_q

    return raw_list[:2], core_q


def _is_vinted_eligible_item(product_label: str, post_text: str, identified_item: str = "") -> bool:
    blob = f"{product_label}\n{identified_item}\n{post_text[:400]}"
    if VINTED_EXCLUDED_CATEGORIES_RE.search(blob):
        return False
    return True


def _filter_vinted_candidates_with_llm(
    client: genai.Client | None,
    http: httpx.Client,
    product_label: str,
    identified_item: str,
    promo_eur: float,
    candidates: list[dict],
    stage1_models: list[str] | None,
    fallback_verifiers: list[str] | None,
    state: dict | None,
    cfg: dict | None,
    disabled_stage1: set[str] | None,
    disabled_verifiers: set[str] | None,
) -> tuple[list[dict], bool]:
    """Filtra semanticamente candidatos da Vinted (PT/ES/FR/IT/EN/DE/NL) para garantir o MESMO produto."""
    if not candidates:
        return [], True
    if client is None or not (stage1_models or fallback_verifiers):
        return candidates, False

    cand_lines: list[str] = []
    for idx, c in enumerate(candidates, 1):
        parts = [f"Título: {c['title']}"]
        if c.get("brand_title"):
            parts.append(f"Marca: {c['brand_title']}")
        if c.get("size_label"):
            parts.append(f"Tam.: {c['size_label']}")
        if c.get("status_label"):
            parts.append(f"Estado: {c['status_label']}")
        parts.append(f"Preço: {c['asking_eur']:.2f} EUR")
        cand_lines.append(f"{idx}. " + " | ".join(parts))

    target_desc = product_label
    if identified_item and normalize_text(identified_item) != normalize_text(product_label):
        target_desc = f"{product_label} ({identified_item})"
    price_s = f"{promo_eur:.2f} EUR" if promo_eur > 0 else "N/A"

    prompt = f"""Atuas como validador rigoroso de equivalência de produtos para anúncios da Vinted europeia (os títulos podem estar em português, espanhol, francês, italiano, inglês, alemão ou neerlandês).

Artigo alvo (oferta que o utilizador quer comprar):
{target_desc}
Preço da oferta nova: {price_s}

Anúncios candidatos na Vinted:
{chr(10).join(cand_lines)}

Regras estritas — aprova APENAS os números (IDs) que sejam claramente o MESMO produto (ou exatamente o mesmo modelo/tipo e função na mesma marca):
1. REJEITA sempre produtos de tipo/categoria diferente, mesmo sendo da mesma marca (ex.: pistola de brincar ou mala/bolso quando o alvo é pista de berlindes; t-shirt, meias ou calções quando o alvo são calças; mala de viagem quando o alvo é porta-cartões).
2. REJEITA anúncios com título vago/incompleto onde não seja possível confirmar que se trata do mesmo artigo (ex.: apenas "Bolso niña" ou apenas o nome da marca).
3. REJEITA acessórios avulsos, peças soltas, caixas vazias ou conjuntos de outros artigos.
4. REJEITA incompatibilidade de público/género/faixa etária (ex.: artigo de criança/8 anos quando o alvo é adulto ou bebé de 1 ano; mulher quando o alvo é homem).
5. ACEITA traduções válidas do mesmo artigo noutra língua (ex.: "pista de berlindes" = "pista de canicas" = "circuit à billes" = "pista per biglie" = "marble run"; "calças" = "pantalon" = "trousers").
6. Na dúvida, REJEITA (é preferível devolver lista vazia do que mostrar um artigo errado).

Responde APENAS com JSON válido:
{{"aprovados": [1, 2]}}"""

    parsed, used_m = _call_fast_json_llm(
        client=client,
        http=http,
        prompt=prompt,
        stage1_models=list(stage1_models or []),
        fallback_verifiers=list(fallback_verifiers or []),
        state=state if isinstance(state, dict) else {},
        cfg=cfg if isinstance(cfg, dict) else {},
        disabled_stage1=disabled_stage1 if isinstance(disabled_stage1, set) else set(),
        disabled_verifiers=disabled_verifiers if isinstance(disabled_verifiers, set) else set(),
    )
    if not isinstance(parsed, dict) or not isinstance(parsed.get("aprovados"), list):
        return candidates, False

    approved_ids: set[int] = set()
    for x in parsed.get("aprovados") or []:
        try:
            n = int(x)
            if 1 <= n <= len(candidates):
                approved_ids.add(n)
        except (TypeError, ValueError):
            continue

    kept = [c for idx, c in enumerate(candidates, 1) if idx in approved_ids]
    log.info(
        "[Manual] Validação semântica Vinted (%s): %d/%d candidato(s) confirmado(s).",
        used_m or "?",
        len(kept),
        len(candidates),
    )
    return kept, True


def _deterministic_vinted_fallback_match(
    cand: dict,
    product_label: str,
    identified_item: str,
    core_query: str,
    target_type: str,
) -> bool:
    """Filtro determinístico estrito (usado apenas se a validação semântica LLM falhar)."""
    title = str(cand.get("title") or "")
    brand_title = str(cand.get("brand_title") or "")
    item_types = _detect_vinted_item_types(title)
    if not target_type and (item_types & (VINTED_APPAREL_STRICT_TYPES | {"shoes", "bag"})):
        return False

    brand_toks = set(re.findall(r"[a-z0-9]+", normalize_text(brand_title)))
    brand_lead, _all_q, dist_q = _extract_alt_product_tokens(core_query)
    if brand_lead:
        brand_toks.add(brand_lead)

    # Check non-brand distinctive tokens in title (never satisfied by brand_title alone!)
    title_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(title)))
    non_brand_title = title_tokens - brand_toks

    _, _, label_dist = _extract_alt_product_tokens(f"{product_label} {identified_item}")
    non_brand_target = (dist_q | label_dist) - brand_toks
    if not non_brand_target:
        return bool(non_brand_title)

    if non_brand_target & non_brand_title:
        return True

    # Allow concatenated model spellings (e.g., "Alufit" for "Alu Fit")
    joined = "".join(
        t for t in re.findall(r"[a-z0-9]+", normalize_text(core_query)) if t in non_brand_target
    )
    if len(joined) >= 5 and joined in re.sub(r"[^a-z0-9]+", "", normalize_text(title)):
        return True

    return False


def search_vinted_manual_alternatives(
    http: httpx.Client,
    product_label: str,
    promo_eur: float,
    post_text: str,
    identified_item: str,
    provider_state: dict | None,
    state: dict | None,
    cfg: dict | None,
    search_meta: dict | None = None,
    preferred_query: str | list[str] = "",
    client: genai.Client | None = None,
    stage1_models: list[str] | None = None,
    fallback_verifiers: list[str] | None = None,
    disabled_stage1: set[str] | None = None,
    disabled_verifiers: set[str] | None = None,
) -> tuple[list[dict], bool]:
    if not APIFY_API_TOKEN:
        return [], False
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if not cfg_d.get("vinted_enabled", True):
        return [], False

    if not _is_vinted_eligible_item(product_label, post_text, identified_item):
        log.info("[Manual] Vinted ignorada (categoria consumível/higiene): %s", product_label[:80])
        return [], False

    p_map = provider_state if isinstance(provider_state, dict) else {}
    v_state = p_map.setdefault("vinted", {"disabled": False})
    if v_state.get("disabled"):
        return [], False

    cap = get_search_provider_cap("vinted", cfg_d)
    today_cnt, _month_cnt = get_search_usage_counts(state, "vinted")
    if cap > 0 and today_cnt >= cap:
        log.info("[Manual] Vinted no teto diário (%d/%d) — a saltar.", today_cnt, cap)
        v_state["disabled"] = True
        return [], False

    target_type = _detect_vinted_target_type(product_label, identified_item)
    target_aud = _detect_vinted_audience(f"{product_label} {identified_item} {post_text[:300]}")
    vinted_keywords, core_query = _build_vinted_keywords_and_core(preferred_query, product_label, target_type)
    if not vinted_keywords or not core_query:
        return [], False

    shipping_eur = max(0.0, to_float(cfg_d.get("vinted_estimated_shipping_eur", 3.0), 3.0))

    actor_id = str(cfg_d.get("vinted_actor_id") or "epicscrapers/vinted-search-scraper").strip()
    actor_slug = actor_id.replace("/", "~")
    country = str(cfg_d.get("vinted_country") or "pt").strip().lower() or "pt"
    cfg_max_p = int(cfg_d.get("vinted_max_products", 8) or 8)
    max_products = max(
        3,
        min(
            20,
            max(cfg_max_p, 12)
            if (target_type in VINTED_APPAREL_STRICT_TYPES or len(vinted_keywords) >= 2)
            else cfg_max_p,
        ),
    )
    raw_conds = cfg_d.get("vinted_conditions")
    if isinstance(raw_conds, list) and raw_conds:
        conditions = [str(c).strip() for c in raw_conds if str(c).strip()]
    else:
        conditions = ["new_with_tags", "new_without_tags", "very_good"]

    payload: dict = {
        "keywords": vinted_keywords,
        "country": country,
        "sortBy": "price_low_to_high",
        "conditions": conditions,
        "maxProducts": max_products,
        "includeDetails": False,
        "includeSellerProfile": False,
        "includeSellerReviews": False,
        "trackPriceChanges": False,
    }
    if promo_eur > 0:
        payload["maxPrice"] = round(promo_eur, 2)

    try:
        resp = http.post(
            f"https://api.apify.com/v2/acts/{actor_slug}/run-sync-get-dataset-items",
            params={"format": "json", "clean": "true"},
            headers={
                "Authorization": f"Bearer {APIFY_API_TOKEN}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=45,
        )
        if resp.status_code in (401, 402, 403):
            log.warning("Apify Vinted indisponível/sem saldo (%d) — desativado nesta execução.", resp.status_code)
            record_search_provider_error(state, "vinted", f"erro {resp.status_code}", blocked=True)
            v_state["disabled"] = True
            return [], False
        if resp.status_code == 429:
            log.warning("Apify Vinted atingiu limite 429.")
            record_search_provider_error(state, "vinted", "limite 429")
            return [], False
        if resp.status_code >= 400:
            log.warning("Apify Vinted devolveu %d (%s).", resp.status_code, resp.text[:160])
            record_search_provider_error(state, "vinted", f"erro {resp.status_code}")
            return [], False

        raw_items = resp.json()
        clear_search_provider_error(state, "vinted")
        t_cnt, m_cnt = increment_search_usage(state, "vinted")
        badge = format_provider_usage_badge("vinted", t_cnt, m_cnt, cap)
        if isinstance(search_meta, dict):
            if "vinted" not in search_meta.setdefault("sources", []):
                search_meta["sources"].append("vinted")
            if badge:
                search_meta.setdefault("source_usage", {})["vinted"] = badge

        kw_log = " | ".join(vinted_keywords)
        if not isinstance(raw_items, list) or not raw_items:
            log.info("[Manual] Vinted '%s' -> 0 resultados%s", kw_log, f" [{badge}]" if badge else "")
            return [], True

        brand, _all_core, _dist_core = _extract_alt_product_tokens(core_query)
        kw_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(" ".join(vinted_keywords)))) - FP_STOPWORDS
        target_norm = normalize_text(f"{product_label} {core_query}")
        active_noise = [w for w in VINTED_ACCESSORY_NOISE_WORDS if w not in target_norm]
        enforce_adult = (
            (target_aud["men"] or target_aud["women"])
            or (target_type in (VINTED_APPAREL_STRICT_TYPES | {"shoes"}) and not target_aud["kids"])
        )

        pre_scored: list[tuple] = []
        seen_urls: set[str] = set()

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            url = normalize_http_url(str(item.get("url") or "").strip())
            if not _valid_http_url(url) or url in seen_urls:
                continue

            status_id = item.get("status_id")
            try:
                status_id_int = int(status_id) if status_id is not None else None
            except (TypeError, ValueError):
                status_id_int = None
            status_raw = str(item.get("status") or "").strip()

            if status_id_int is not None:
                if status_id_int not in VINTED_GOOD_STATUS_IDS:
                    continue
                status_label = VINTED_STATUS_LABELS.get(status_id_int, status_raw or "Bom estado")
                status_prio = {6: 0, 1: 1, 2: 2}.get(status_id_int, 3)
            else:
                if not status_raw or not VINTED_GOOD_STATUS_RE.search(status_raw):
                    continue
                status_label = truncate_utf16(status_raw, 24)
                status_prio = 2

            asking_eur, curr_code = _parse_vinted_money(item.get("price"))
            if curr_code and curr_code != "EUR":
                continue
            if asking_eur <= 0:
                continue

            total_item_eur, tot_curr = _parse_vinted_money(item.get("total_item_price"))
            if tot_curr and tot_curr != "EUR":
                continue
            if total_item_eur < asking_eur:
                fee_eur, _ = _parse_vinted_money(item.get("service_fee"))
                if fee_eur <= 0:
                    fee_eur = round(asking_eur * 0.05 + 0.70, 2)
                total_item_eur = round(asking_eur + fee_eur, 2)

            est_total_eur = round(total_item_eur + shipping_eur, 2)
            if promo_eur > 0 and est_total_eur >= promo_eur:
                continue

            title = str(item.get("title") or "").strip()
            brand_title = str(item.get("brand_title") or "").strip()
            size_title = str(item.get("size_title") or "").strip()
            if not title:
                continue

            norm_blob = normalize_text(f"{title} {brand_title}")
            if any(re.search(rf"\b{re.escape(w)}\b", norm_blob) for w in active_noise):
                continue

            # 1. Garment / product type compatibility check
            item_types = _detect_vinted_item_types(title)
            if target_type:
                if target_type in VINTED_APPAREL_STRICT_TYPES:
                    if target_type not in item_types:
                        continue
                elif item_types and target_type not in item_types:
                    continue
            elif item_types & (VINTED_APPAREL_STRICT_TYPES | {"shoes"}):
                # Target is not apparel/shoes, so reject obvious clothing/shoes listings
                continue

            # 2. Audience (adult vs kids, men vs women) compatibility check
            item_aud = _detect_vinted_audience(f"{title} {size_title}")
            if enforce_adult and item_aud["kids"]:
                continue
            if target_aud["kids"] and (item_aud["men"] or item_aud["women"]):
                continue
            if target_aud["men"] and item_aud["women"]:
                continue
            if target_aud["women"] and item_aud["men"]:
                continue

            item_tokens = set(re.findall(r"[a-z0-9]+", norm_blob))
            brand_hit = bool(brand and brand in item_tokens)
            if brand and not brand_hit:
                continue

            seen_urls.add(url)
            title_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(title)))
            brand_toks = set(re.findall(r"[a-z0-9]+", normalize_text(brand_title)))
            if brand:
                brand_toks.add(brand)
            kw_title_hits = len((kw_tokens - brand_toks) & title_tokens)
            pre_scored.append(
                (
                    -kw_title_hits,
                    status_prio,
                    est_total_eur,
                    {
                        "title": truncate_utf16(title, 70),
                        "brand_title": truncate_utf16(brand_title, 40),
                        "asking_eur": asking_eur,
                        "est_total_eur": est_total_eur,
                        "savings_eur": round(promo_eur - est_total_eur, 2) if promo_eur > 0 else 0.0,
                        "status_label": status_label,
                        "size_label": truncate_utf16(size_title, 20) if size_title else "",
                        "url": url,
                        "_status_prio": status_prio,
                    },
                )
            )

        pre_scored.sort(key=lambda x: (x[0], x[1], x[2]))
        pre_candidates = [row[3] for row in pre_scored[:12]]

        if pre_candidates:
            verified_cands, llm_used = _filter_vinted_candidates_with_llm(
                client=client,
                http=http,
                product_label=product_label,
                identified_item=identified_item,
                promo_eur=promo_eur,
                candidates=pre_candidates,
                stage1_models=stage1_models,
                fallback_verifiers=fallback_verifiers,
                state=state,
                cfg=cfg,
                disabled_stage1=disabled_stage1,
                disabled_verifiers=disabled_verifiers,
            )
            if not llm_used:
                verified_cands = [
                    c
                    for c in pre_candidates
                    if _deterministic_vinted_fallback_match(
                        c, product_label, identified_item, core_query, target_type
                    )
                ]
        else:
            verified_cands = []

        verified_cands.sort(key=lambda c: (c["_status_prio"], c["est_total_eur"]))
        matches = [
            {k: v for k, v in c.items() if k not in ("brand_title", "_status_prio")}
            for c in verified_cands[:2]
        ]
        log.info(
            "[Manual] Vinted '%s' (tipo=%s) -> %d anúncio(s) bruto(s), %d pré-filtrado(s), %d válido(s)%s",
            kw_log,
            target_type or "-",
            len(raw_items),
            len(pre_candidates),
            len(matches),
            f" [{badge}]" if badge else "",
        )
        return matches, True
    except Exception as exc:
        log.warning("Erro temporário na Apify Vinted (%s).", exc)
        return [], False


def _derive_fallback_article_label(
    verdict: dict | None,
    post_text: str,
    final_url: str = "",
    asin: str | None = None,
    has_image: bool = False,
) -> str:
    v = verdict if isinstance(verdict, dict) else {}
    v_prod = str(v.get("produto") or "").strip()
    if v_prod and any(ch.isalnum() for ch in v_prod) and normalize_text(v_prod) not in (
        "produto nao identificado",
        "nao identificado",
        "desconhecido",
    ):
        return truncate_utf16(v_prod, 120)

    prod_words = _extract_product_words(post_text, min_first_line_words=2)
    cleaned_q = " ".join(prod_words[:10]).strip()
    if cleaned_q and any(ch.isalnum() for ch in cleaned_q) and not cleaned_q.lower().startswith("link enviado"):
        return truncate_utf16(cleaned_q, 120)

    url_q = build_manual_fallback_query(final_url, asin)
    if url_q and any(ch.isalnum() for ch in url_q):
        return truncate_utf16(url_q, 120)

    for ln in post_text.splitlines():
        s = URL_RE.sub("", ln).strip()
        if s and any(ch.isalnum() for ch in s) and not s.lower().startswith("link enviado"):
            return truncate_utf16(s, 120)

    return "Artigo da publicação encaminhada" if not has_image else "Artigo da imagem encaminhada"


def suggest_manual_alternatives(
    client: genai.Client,
    http: httpx.Client,
    post_text: str,
    verdict: dict | None,
    enriched_results: list[dict] | None,
    search_meta: dict | None,
    provider_state: dict,
    state: dict,
    cfg: dict,
    stage1_models: list[str],
    fallback_verifiers: list[str],
    disabled_stage1: set[str],
    disabled_verifiers: set[str],
    is_amazon_deal: bool = False,
    image_bytes: bytes | None = None,
    final_url: str = "",
    asin: str | None = None,
    approved: bool = False,
    prechecked_amazon_eu: dict | None = None,
    amazon_eu_already_checked: bool = False,
    amazon_eu_rescued: bool = False,
) -> dict:
    if not cfg.get("manual_suggest_alternatives", True):
        return {
            "identified_item": "",
            "cheaper_same": [],
            "amazon_eu_cheaper": None,
            "vinted_same": [],
            "vinted_searched": False,
            "other_brands": [],
            "model": "",
        }

    v = verdict if isinstance(verdict, dict) else {}
    fallback_label = _derive_fallback_article_label(
        v, post_text, final_url=final_url, asin=asin, has_image=bool(image_bytes)
    )
    promo_eur = to_float(v.get("preco_promo_eur"), 0.0) or to_float(extract_promo_price_eur(post_text), 0.0)
    just = str(v.get("justificacao") or "").strip()

    # 1. Same item cheaper in another store (0 extra API calls)
    cheaper_same = find_cheaper_same_product_offers(
        v, enriched_results, promo_eur, is_amazon_deal=is_amazon_deal, max_items=2
    )

    # 2. Always identify the article AND suggest 1 to 2 concrete alternatives of the SAME product type
    #    whether the deal was approved or rejected, even when no cheaper or better value option exists.
    price_ctx = f"{promo_eur:.2f} EUR" if promo_eur > 0 else "não especificado"
    url_ctx = final_url or "N/A"
    if approved:
        eval_ctx = f"Estado da avaliação: APROVADA ({just or 'desconto real confirmado face ao mercado'})."
    else:
        eval_ctx = f"Motivo da rejeição: {just or 'Desconto insuficiente ou sem referências externas confirmadas.'}"
    prompt = f"""O utilizador encaminhou manualmente uma publicação porque tem interesse neste tipo de artigo. Quer a oferta compense quer não compense — e mesmo que NÃO exista nenhuma alternativa mais barata nem com melhor relação qualidade/preço no mercado — tens de:
1) Identificar claramente que artigo/categoria é (ex.: "Frigideira antiaderente 28 cm", "Coluna Bluetooth portátil", "Aparador de barba elétrico"), usando o texto, o URL e a imagem (se anexada).
2) Gerar `queries_vinted` (lista de 1 a 2 pesquisas curtas e específicas para a Vinted europeia PT/ES/FR/IT): a) em eletrónica, malas ou calçado com nome de modelo único, usa 1 pesquisa "Marca Modelo" (ex.: ["Samsonite Alu Fit"], ["Adidas Tensaur 3.0"]); b) em linhas de vestuário com várias peças, inclui SEMPRE o tipo de peça em 2 idiomas (ex.: ["Puma teamGOAL pantalon", "Puma teamGOAL calças"]); c) em brinquedos, casa ou artigos SEM código de modelo único (ex.: "Lehoo Castle Pista de berlindes Montessori"), NUNCA metas só o nome da marca — combina SEMPRE Marca + palavra-chave do produto em francês e espanhol/português (ex.: ["Lehoo Castle circuit billes", "Lehoo Castle canicas"]).
3) Recomendar SEMPRE 1 a 2 alternativas concretas e atuais da MESMA CATEGORIA/FUNÇÃO de OUTRA MARCA (ex.: se o artigo encaminhado for uma frigideira e não houver nada mais barato, recomenda na mesma 1 a 2 boas frigideiras de referência de outra marca).

Artigo detetado: {fallback_label}
Preço da oferta encaminhada: {price_ctx}
URL da oferta: {url_ctx}
{eval_ctx}
Texto original: {post_text[:500]}

Regras obrigatórias:
- NUNCA devolvas `alternativas` vazia e NUNCA digas que não há alternativas.
- Indica sempre o NOME E VERSÃO EXATOS de modelos reais e atualmente à venda (ex.: "Nike Flex Runner 3" em vez de "Nike Flex Runner Kids", "Puma Flyer Runner Jr" em vez de "Puma Kids Ignite").
- Mantém-te SEMPRE numa faixa de orçamento realista face a {price_ctx} (idealmente até ~2× esse valor quando existirem concorrentes na mesma gama; ex.: para um aspirador de 46 €, sugere modelos económicos/gama de entrada comparáveis e NÃO saltes para modelos premium de 250–350 €). Só ultrapasses essa faixa se o artigo for de nicho sem alternativas próximas.
- Evita repetir a mesma marca do artigo encaminhado sempre que existam marcas concorrentes.
- Para cada alternativa, indica `relacao` ("mais barata", "melhor qualidade/preço" ou "referência na categoria"), uma `query_pesquisa` curta e direta para encontrar a página do produto (ex.: "Nike Flex Runner 3 comprar") e um `motivo` factual em 1 frase curta (máx. 140 caracteres) SEM inventar preços em euros (o preço real será verificado automaticamente na web). Responde sempre em português de Portugal.

Responde APENAS com JSON válido:
{{
  "artigo_identificado": "Tipo/categoria e descrição objetiva do artigo encaminhado",
  "queries_vinted": ["Marca Modelo ou Marca + termo-chave em FR/ES"],
  "alternativas": [
    {{
      "produto": "Marca e modelo exato atual (outra marca)",
      "relacao": "mais barata | melhor qualidade/preço | referência na categoria",
      "query_pesquisa": "Marca Modelo comprar",
      "motivo": "1 frase curta e factual sobre qualidade/conforto/desempenho sem citar preços estimados."
    }}
  ]
}}"""

    text_is_sparse = len(_clean_query_line(post_text)) < 3
    parsed, used_model = _call_fast_json_llm(
        client=client,
        http=http,
        prompt=prompt,
        stage1_models=stage1_models,
        fallback_verifiers=fallback_verifiers,
        state=state,
        cfg=cfg,
        disabled_stage1=disabled_stage1,
        disabled_verifiers=disabled_verifiers,
        image_bytes=image_bytes,
        prefer_vision=bool(image_bytes and text_is_sparse),
    )

    identified_item = ""
    if isinstance(parsed, dict):
        identified_item = truncate_utf16(str(parsed.get("artigo_identificado") or "").strip(), 130)
    if not identified_item:
        identified_item = fallback_label

    other_brands: list[dict] = []
    raw_alts = parsed.get("alternativas") if isinstance(parsed, dict) else None
    if isinstance(raw_alts, list):
        seen_names: set[str] = set()
        for alt in raw_alts:
            if not isinstance(alt, dict):
                continue
            alt_prod = truncate_utf16(str(alt.get("produto") or "").strip(), 110)
            alt_rel = truncate_utf16(str(alt.get("relacao") or "").strip(), 40)
            alt_reason = truncate_utf16(str(alt.get("motivo") or "").strip(), 150)
            alt_query = str(alt.get("query_pesquisa") or "").strip() or f"{alt_prod} comprar"
            if not alt_prod:
                continue
            norm_alt = normalize_text(alt_prod)
            if norm_alt in seen_names:
                continue
            seen_names.add(norm_alt)

            alt_ref_eur = max(promo_eur, to_float(v.get("preco_mercado_habitual_eur"), 0.0))
            verified = _verify_alternative_price(
                http=http,
                query=alt_query,
                provider_state=provider_state,
                state=state,
                cfg=cfg,
                search_meta=search_meta,
                ref_price_eur=alt_ref_eur,
                product_name=alt_prod,
                promo_eur=promo_eur,
            )
            ver_price = verified.get("price_eur")
            if (
                promo_eur > 0
                and isinstance(ver_price, (int, float))
                and ver_price > promo_eur
                and normalize_text(alt_rel) == "mais barata"
            ):
                alt_rel = "referência na categoria"
            other_brands.append(
                {
                    "produto": alt_prod,
                    "relacao": alt_rel,
                    "motivo": alt_reason,
                    "price_eur": ver_price,
                    "store_label": verified.get("store_label", ""),
                    "url": verified.get("url", ""),
                }
            )
            if len(other_brands) >= 2:
                break

    # 3. Deterministic safety net: if all LLMs failed or returned empty, still search & recommend an alternative
    if not other_brands and identified_item:
        cat_query = f"{identified_item} comprar"
        alt_ref_eur = max(promo_eur, to_float(v.get("preco_mercado_habitual_eur"), 0.0))
        verified_fb = _verify_alternative_price(
            http=http,
            query=cat_query,
            provider_state=provider_state,
            state=state,
            cfg=cfg,
            search_meta=search_meta,
            ref_price_eur=alt_ref_eur,
            product_name=f"Alternativa na categoria: {identified_item}",
            promo_eur=promo_eur,
        )
        other_brands.append(
            {
                "produto": f"Alternativa na categoria: {identified_item}",
                "relacao": "referência na categoria",
                "motivo": "Sugestão automática na mesma categoria para comparação direta.",
                "price_eur": verified_fb.get("price_eur"),
                "store_label": verified_fb.get("store_label", ""),
                "url": verified_fb.get("url", ""),
            }
        )

    llm_vinted_queries: list[str] = []
    if isinstance(parsed, dict):
        raw_vq = parsed.get("queries_vinted")
        if isinstance(raw_vq, list):
            llm_vinted_queries = [str(x).strip() for x in raw_vq if str(x).strip()]
        elif isinstance(raw_vq, str) and raw_vq.strip():
            llm_vinted_queries = [raw_vq.strip()]
        elif parsed.get("query_vinted"):
            llm_vinted_queries = [str(parsed.get("query_vinted")).strip()]
    vinted_target = str(v.get("produto") or "").strip() or fallback_label
    vinted_same, vinted_searched = search_vinted_manual_alternatives(
        http=http,
        product_label=vinted_target,
        promo_eur=promo_eur,
        post_text=post_text,
        identified_item=identified_item,
        provider_state=provider_state,
        state=state,
        cfg=cfg,
        search_meta=search_meta,
        preferred_query=llm_vinted_queries,
        client=client,
        stage1_models=stage1_models,
        fallback_verifiers=fallback_verifiers,
        disabled_stage1=disabled_stage1,
        disabled_verifiers=disabled_verifiers,
    )

    amazon_eu_cheaper = None
    if not amazon_eu_rescued:
        if amazon_eu_already_checked:
            amazon_eu_cheaper = prechecked_amazon_eu
        elif asin and promo_eur > 0:
            amazon_eu_cheaper = check_amazon_eu_cheaper(
                http=http,
                asin=asin,
                current_promo_eur=promo_eur,
                final_url=final_url,
                product_label=vinted_target,
                condicoes=str(v.get("condicoes") or ""),
                provider_state=provider_state,
                state=state,
                cfg=cfg,
                search_meta=search_meta,
                market_eur=to_float(v.get("preco_mercado_habitual_eur"), 0.0),
            )

    return {
        "identified_item": identified_item,
        "cheaper_same": cheaper_same,
        "amazon_eu_cheaper": amazon_eu_cheaper,
        "vinted_same": vinted_same,
        "vinted_searched": vinted_searched,
        "other_brands": other_brands,
        "model": used_model,
    }


def format_manual_alternatives_lines(alternatives: dict | None) -> list[str]:
    if not isinstance(alternatives, dict):
        return []
    esc = html.escape
    lines: list[str] = []

    identified = str(alternatives.get("identified_item") or "").strip()
    if identified:
        lines.append("")
        lines.append(f"<b>Artigo identificado:</b> {esc(identified)}")

    cheaper_same = alternatives.get("cheaper_same") or []
    if isinstance(cheaper_same, list) and cheaper_same:
        lines.append("")
        lines.append("<b>Mesmo artigo mais barato:</b>")
        for item in cheaper_same[:2]:
            if not isinstance(item, dict):
                continue
            store = str(item.get("store") or "Loja").strip()
            price = to_float(item.get("price_eur"), 0.0)
            sav = to_float(item.get("savings_eur"), 0.0)
            url = normalize_http_url(str(item.get("url") or ""))
            store_html = (
                f'<a href="{esc(url, quote=True)}">{esc(store)}</a>'
                if _valid_http_url(url)
                else esc(store)
            )
            sav_txt = f" (-{sav:.2f} €)" if sav > 0 else ""
            lines.append(f"• {store_html} — <b>{price:.2f} €</b>{esc(sav_txt)}")

    eu_alt = alternatives.get("amazon_eu_cheaper")
    if isinstance(eu_alt, dict):
        _eu_p, eu_h = format_amazon_eu_alt_parts(eu_alt)
        if eu_h:
            lines.append("")
            lines.append(eu_h)

    vinted_same = alternatives.get("vinted_same") or []
    vinted_searched = bool(alternatives.get("vinted_searched"))
    if isinstance(vinted_same, list) and vinted_same:
        lines.append("")
        lines.append("<b>Na Vinted (em bom estado):</b>")
        for item in vinted_same[:2]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "Anúncio Vinted").strip()
            asking = to_float(item.get("asking_eur"), 0.0)
            est_tot = to_float(item.get("est_total_eur"), 0.0)
            status_lbl = str(item.get("status_label") or "").strip()
            size_lbl = str(item.get("size_label") or "").strip()
            url = normalize_http_url(str(item.get("url") or ""))
            title_html = (
                f'<a href="{esc(url, quote=True)}">{esc(title)}</a>'
                if _valid_http_url(url)
                else esc(title)
            )
            details: list[str] = []
            if status_lbl:
                details.append(status_lbl)
            if size_lbl:
                details.append(f"Tam. {size_lbl}")
            det_txt = f" · {' · '.join(details)}" if details else ""
            lines.append(
                f"• {title_html} — <b>{asking:.2f} €</b> (~{est_tot:.2f} € c/ taxas e portes){esc(det_txt)}"
            )
    elif vinted_searched:
        lines.append("")
        lines.append("<b>Na Vinted (em bom estado):</b> sem anúncios mais baratos encontrados.")

    other_brands = alternatives.get("other_brands") or []
    if isinstance(other_brands, list) and other_brands:
        lines.append("")
        lines.append("<b>Alternativa(s) recomendada(s):</b>")
        for item in other_brands[:2]:
            if not isinstance(item, dict):
                continue
            prod = str(item.get("produto") or "").strip()
            if not prod:
                continue
            rel = str(item.get("relacao") or "").strip()
            motivo = str(item.get("motivo") or "").strip()
            price = item.get("price_eur")
            store_lbl = str(item.get("store_label") or "").strip()
            url = normalize_http_url(str(item.get("url") or ""))

            meta_parts: list[str] = []
            if isinstance(price, (int, float)) and price > 0:
                if _valid_http_url(url) and store_lbl:
                    meta_parts.append(f'~{price:.2f} € em <a href="{esc(url, quote=True)}">{esc(store_lbl)}</a>')
                else:
                    meta_parts.append(f"~{price:.2f} €")
            elif _valid_http_url(url) and store_lbl:
                meta_parts.append(f'ver em <a href="{esc(url, quote=True)}">{esc(store_lbl)}</a>')
            else:
                meta_parts.append("preço a confirmar")

            if rel:
                meta_parts.append(rel)

            head = f"• <b>{_esc_tg_text(prod)}</b> ({', '.join(meta_parts)})"
            if motivo:
                lines.append(f"{head} — {_esc_tg_text(motivo)}")
            else:
                lines.append(head)

    return lines


def format_manual_verdict_html(
    source_label: str,
    verdict: dict,
    approved: bool,
    stage1_model: str,
    audit_status: str,
    search_meta: dict,
    channel_history_summary: str = "",
    alternatives: dict | None = None,
    cfg: dict | None = None,
) -> str:
    esc = html.escape
    produto = str(verdict.get("produto") or "Produto não identificado").strip()
    promo = to_float(verdict.get("preco_promo_eur"), 0.0)
    mkt = to_float(verdict.get("preco_mercado_habitual_eur"), 0.0)
    conf = str(verdict.get("confianca", "baixa")).strip().lower()
    cond = str(verdict.get("condicoes") or "Nenhuma").strip()
    fontes = truncate_utf16(str(verdict.get("fontes") or "").strip(), 260)
    qualidade = truncate_utf16(format_quality_value_text(verdict), 220)
    just = truncate_utf16(str(verdict.get("justificacao") or "Sem justificação disponível.").strip(), 600)
    hist_tag = " | Mínimo histórico" if verdict.get("minimo_historico_real") else ""

    if approved:
        is_super = bool(verdict.get("super_deal")) or is_super_deal(
            verdict, cfg=cfg, search_meta=search_meta
        )
        badge = "🔥 <b>IMPERDÍVEL</b>" if is_super else "✅ <b>COMPENSA</b>"
    elif conf != "alta":
        badge = "⚠️ <b>SEM EVIDÊNCIA SUFICIENTE</b>"
    else:
        badge = "❌ <b>NÃO COMPENSA</b>"

    if promo > 0 and mkt > promo:
        poup = round(mkt - promo, 2)
        disc = round((poup / mkt) * 100)
        price_line = (
            f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> {mkt:.2f} € "
            f"(<b>-{disc}%</b> / poupas {poup:.2f} €){esc(hist_tag)}"
        )
    elif promo > 0 and mkt > 0:
        diff = round(((promo - mkt) / mkt) * 100)
        price_line = f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> {mkt:.2f} € (+{diff}% acima do habitual)"
    elif promo > 0:
        price_line = f"<b>Promo:</b> {promo:.2f} € | <b>Habitual:</b> indisponível"
    else:
        price_line = "<b>Preço:</b> não identificado com clareza"

    sources_used = format_search_sources_label(search_meta)
    store_links = get_store_links(search_meta, max_links=5, verdict=verdict)
    produto = truncate_utf16(produto, 240)
    cond = truncate_utf16(cond, 240)
    audit_label = truncate_utf16((audit_status or "-").strip(), 140)
    lines = [
        f"{badge} — <b>{_esc_tg_text(produto)}</b>",
        price_line,
        f"<b>Origem:</b> {_esc_tg_text(source_label)} | <b>Confiança:</b> {esc(conf)} | <b>Condições:</b> {_esc_tg_text(cond)}",
    ]
    if fontes:
        lines.append(f"<b>Referências:</b> {_esc_tg_text(fontes)}")
    if store_links:
        links_html = " · ".join(
            f'<a href="{esc(item["url"], quote=True)}">{esc(item["label"])}</a>'
            for item in store_links
        )
        lines.append(f"<b>Lojas pesquisadas:</b> {links_html}")
    ch_hist = truncate_utf16(str(channel_history_summary or "").strip(), 180)
    if ch_hist:
        lines.append(f"<b>Histórico canais:</b> {esc(ch_hist)}")
    if qualidade:
        lines.append(f"<b>Qualidade/preço:</b> {_esc_tg_text(qualidade)}")
    lines.append("")
    lines.append(_esc_tg_text(just))
    alt_lines = format_manual_alternatives_lines(alternatives)
    if alt_lines:
        lines.extend(alt_lines)
    lines.append("")
    lines.append(
        f"<i>Pesquisa: {esc(sources_used)} | Etapa 1: {esc(stage1_model)} | Auditoria: {esc(audit_label)}</i>"
    )
    return "\n".join(lines)


def process_manual_messages(
    client: genai.Client,
    http: httpx.Client,
    state: dict,
    cfg: dict,
    provider_state: dict,
    search_providers: list[str],
    exa_search_type: str,
    stage1_models: list[str],
    priority_verifiers: list[str],
    standard_verifiers: list[str],
    fallback_verifiers: list[str],
    fallback_set: set[str],
    disabled_stage1: set[str],
    bad_stage1: set[str],
    stage1_deadline: float,
    run_url: str,
) -> int:
    allowed_ids = get_allowed_admin_ids(cfg)
    if not allowed_ids:
        return 0

    offset = int(state.get("tg_update_offset", 0) or 0)
    updates = fetch_telegram_updates(http, offset)
    if not updates:
        return 0

    max_manual = int(cfg.get("max_manual_per_run", 5))
    delay_s = to_float(cfg.get("request_delay_seconds", 5), 5.0)
    gemma_delay_s = to_float(cfg.get("gemma_delay_seconds", 15), 15.0)
    has_verifiers = bool(priority_verifiers or standard_verifiers or fallback_verifiers)
    day_start_ts = get_gemini_day_start_ts()
    exhausted_models = state.setdefault("exhausted_models", {})
    disabled_verifiers: set[str] = set()
    handled_evals = 0
    last_model = ""

    for upd in updates:
        upd_id = int(upd.get("update_id", 0) or 0)
        msg = upd.get("message")
        if not isinstance(msg, dict):
            if upd_id >= offset:
                state["tg_update_offset"] = upd_id + 1
            continue

        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_type = str(chat.get("type", "")).lower()
        sender_id = str(sender.get("id", "")).strip()
        chat_id = chat.get("id")
        msg_id = msg.get("message_id")

        if chat_type != "private" or sender_id not in allowed_ids or chat_id is None:
            if upd_id >= offset:
                state["tg_update_offset"] = upd_id + 1
            continue

        raw_text = (msg.get("text") or msg.get("caption") or "").strip()
        if raw_text.startswith("/"):
            parts = raw_text.split(maxsplit=1)
            cmd = parts[0]
            args_text = parts[1] if len(parts) > 1 else ""
            if handle_private_command(cmd, args_text, sender_id, chat_id, msg_id, http, state, cfg, msg=msg, run_url=run_url):
                state["tg_update_offset"] = upd_id + 1
                continue

        if handled_evals >= max_manual or time.monotonic() >= stage1_deadline:
            log.info("Limite de avaliações manuais nesta execução atingido — restantes ficam para a próxima.")
            break

        urls = extract_urls_from_tg_message(msg)
        deal_url = pick_manual_deal_url(urls)
        photos = msg.get("photo")
        photo_file_id = ""
        if isinstance(photos, list) and photos:
            photo_file_id = str(photos[-1].get("file_id", "")).strip()

        if not raw_text and not deal_url and not photo_file_id:
            state["tg_update_offset"] = upd_id + 1
            continue

        source_label = extract_forward_source(msg)
        final_url, asin = resolve_final_url(http, deal_url) if deal_url else ("", None)
        post_text = raw_text or f"Link enviado: {final_url or deal_url}"
        strong_signal = has_strong_signal(post_text, cfg)
        is_amazon_brand = is_amazon_own_brand(post_text)
        is_amz_deal = is_amazon_deal_context(final_url or deal_url, asin, post_text)

        own_alert = parse_own_approved_channel_alert(msg, raw_text)
        if own_alert is not None:
            log.info(
                "[Manual] Alerta já aprovado no canal detetado (%s) — a pesquisar Vinted e alternativas sem contradizer a auditoria.",
                own_alert["verdict"].get("produto", "?"),
            )
            image_bytes = fetch_telegram_file_bytes(http, photo_file_id) if photo_file_id else None
            own_search_meta: dict = {
                "sources": [],
                "source_usage": {},
                "store_links": own_alert.get("store_links") or [],
            }
            own_verdict = own_alert["verdict"]
            manual_cooldown_key = make_cooldown_key(final_url, asin)
            history_days = int(cfg.get("channel_history_days", DEFAULT_CHANNEL_HISTORY_DAYS) or DEFAULT_CHANNEL_HISTORY_DAYS)
            own_promo_eur = to_float(own_verdict.get("preco_promo_eur"), 0.0)
            channel_hist_summary = summarize_channel_history(
                state,
                manual_cooldown_key,
                current_price_eur=own_promo_eur,
                max_days=history_days,
            )
            own_alts = suggest_manual_alternatives(
                client=client,
                http=http,
                post_text=post_text,
                verdict=own_verdict,
                enriched_results=[],
                search_meta=own_search_meta,
                provider_state=provider_state,
                state=state,
                cfg=cfg,
                stage1_models=stage1_models,
                fallback_verifiers=fallback_verifiers,
                disabled_stage1=disabled_stage1,
                disabled_verifiers=disabled_verifiers,
                is_amazon_deal=is_amz_deal,
                image_bytes=image_bytes,
                final_url=final_url or deal_url,
                asin=asin,
                approved=True,
            )
            reply_html = format_manual_verdict_html(
                source_label=source_label,
                verdict=own_verdict,
                approved=True,
                stage1_model=own_alert["stage1_model"],
                audit_status=own_alert["audit_status"],
                search_meta=own_search_meta,
                channel_history_summary=channel_hist_summary,
                alternatives=own_alts,
                cfg=cfg,
            )
            send_telegram(
                http,
                html_text=reply_html,
                deal_url=final_url or deal_url,
                run_url=run_url,
                chat_id=chat_id,
                reply_to_message_id=msg_id,
            )
            handled_evals += 1
            state["tg_update_offset"] = upd_id + 1
            continue

        available_stage1 = [
            m
            for m in stage1_models
            if m not in disabled_stage1 and not is_model_blocked(exhausted_models, m)
        ]
        if not available_stage1:
            any_cooldown = any(
                (get_model_exhaustion_info(exhausted_models, m) or {}).get("kind") == "cooldown"
                for m in stage1_models
            )
            pause_html = (
                "⏳ <b>Modelos Gemini em pausa temporária (limite 429).</b>\nTenta encaminhar novamente dentro de alguns minutos."
                if any_cooldown
                else "⏳ <b>Quota diária dos modelos Gemini esgotada.</b>\nTenta encaminhar novamente após as 08:00."
            )
            send_telegram(
                http,
                html_text=pause_html,
                deal_url=final_url or deal_url,
                chat_id=chat_id,
                reply_to_message_id=msg_id,
            )
            state["tg_update_offset"] = upd_id + 1
            continue

        search_input = post_text
        primary_q, _ = build_search_queries(search_input)
        if not primary_q:
            fallback_q = build_manual_fallback_query(final_url or deal_url, asin)
            if fallback_q:
                search_input = fallback_q

        log.info(
            "[Manual] A avaliar mensagem %s (%s, ASIN=%s)...",
            msg_id,
            source_label,
            asin or "-",
        )

        image_bytes = fetch_telegram_file_bytes(http, photo_file_id) if photo_file_id else None
        manual_providers = get_manual_search_providers(cfg)
        enriched_results, compact_evidence, search_meta = run_web_search(
            http,
            search_input,
            provider_state,
            search_providers=manual_providers,
            exa_search_type=exa_search_type,
            asin=asin,
            is_amazon_brand=is_amazon_brand,
            is_amazon_deal=is_amz_deal,
            state=state,
            cfg=cfg,
            allow_serpapi=True,
            min_indep_override=int(cfg.get("manual_search_min_independent_domains", 3) or 3),
        )

        if search_meta["results"] == 0:
            if search_meta.get("had_error"):
                msg_err = (
                    "⚠️ <b>Erro temporário na pesquisa web.</b>\n"
                    "Os motores de pesquisa falharam nesta execução — encaminha novamente daqui a pouco."
                )
            else:
                q_used = (search_meta.get("queries") or [search_input[:100]])[-1]
                nores_alts = suggest_manual_alternatives(
                    client=client,
                    http=http,
                    post_text=post_text,
                    verdict=None,
                    enriched_results=[],
                    search_meta=search_meta,
                    provider_state=provider_state,
                    state=state,
                    cfg=cfg,
                    stage1_models=stage1_models,
                    fallback_verifiers=fallback_verifiers,
                    disabled_stage1=disabled_stage1,
                    disabled_verifiers=disabled_verifiers,
                    is_amazon_deal=is_amz_deal,
                    image_bytes=image_bytes,
                    final_url=final_url or deal_url,
                    asin=asin,
                )
                msg_lines = [
                    "⚠️ <b>Sem preços externos encontrados</b>",
                    f"<b>Pesquisa:</b> <code>{html.escape(q_used)}</code>",
                    "Não foi possível confirmar preços de referência noutros retalhistas para esta oferta.",
                ]
                msg_lines.extend(format_manual_alternatives_lines(nores_alts))
                sources_lbl = format_search_sources_label(search_meta)
                if sources_lbl != "-":
                    msg_lines.extend(["", f"<i>Pesquisa: {html.escape(sources_lbl)}</i>"])
                msg_err = "\n".join(msg_lines)
            send_telegram(
                http,
                html_text=msg_err,
                deal_url=final_url or deal_url,
                run_url=run_url,
                chat_id=chat_id,
                reply_to_message_id=msg_id,
            )
            state["tg_update_offset"] = upd_id + 1
            continue

        if handled_evals > 0:
            next_m = available_stage1[0]
            needed = (
                max(delay_s, gemma_delay_s)
                if is_gemma_model(next_m) or is_gemma_model(last_model)
                else delay_s
            )
            if needed > 0 and (time.monotonic() + needed) < stage1_deadline:
                time.sleep(needed)
        pseudo_post = {
            "id": f"manual/{chat_id}/{msg_id}",
            "text": post_text,
            "url": deal_url,
            "image_url": None,
            "tg_url": "",
        }

        try:
            verdict, used_model = evaluate_deal_with_pool(
                client,
                stage1_models,
                state,
                disabled_stage1,
                bad_stage1,
                source_label,
                pseudo_post,
                image_bytes,
                final_url,
                asin,
                enriched_results,
                search_meta,
                cfg,
                stage1_deadline,
                strong_signal=strong_signal,
                is_amazon_brand=is_amazon_brand,
            )
        except (RateLimitReached, TimeBudgetReached) as exc:
            send_telegram(
                http,
                html_text=f"⏳ <b>Avaliação manual adiada:</b> {html.escape(str(exc))}",
                deal_url=final_url or deal_url,
                chat_id=chat_id,
                reply_to_message_id=msg_id,
            )
            state["tg_update_offset"] = upd_id + 1
            break

        handled_evals += 1
        last_model = used_model

        # Second-chance evidence boost in manual mode when Stage 1 flags baixa confidence
        # and backup search engines (tavily/exa/google_shopping) were not yet queried.
        if (
            str(verdict.get("confianca", "")).strip().lower() != "alta"
            and time.monotonic() + 10 < stage1_deadline
        ):
            used_srcs = set(search_meta.get("sources") or [])
            untried_provs = [
                p for p in manual_providers
                if p not in used_srcs and not provider_state.get(p, {}).get("disabled")
            ]
            can_serp = (
                "google_shopping" not in used_srcs
                and not provider_state.get("serpapi", {}).get("disabled")
            )
            if untried_provs or can_serp:
                boost_query = str(verdict.get("produto") or "").strip() or search_input
                log.info(
                    "[Manual] Etapa 1 devolveu confiança baixa — a reforçar pesquisa (%s%s) para '%s'...",
                    ",".join(untried_provs) or "-",
                    "+google_shopping" if can_serp else "",
                    boost_query[:80],
                )
                boost_enriched, _boost_compact, boost_meta = run_web_search(
                    http,
                    boost_query,
                    provider_state,
                    search_providers=untried_provs if untried_provs else ["ddgs"],
                    exa_search_type=exa_search_type,
                    asin=asin,
                    is_amazon_brand=is_amazon_brand,
                    is_amazon_deal=is_amz_deal,
                    state=state,
                    cfg=cfg,
                    allow_serpapi=can_serp,
                    min_indep_override=3,
                )
                if boost_enriched:
                    enriched_results = _merge_enriched_results(
                        enriched_results, boost_enriched, max_items=12, prefer_incoming_order=True
                    )
                    for b_src in boost_meta.get("sources") or []:
                        if b_src not in search_meta.setdefault("sources", []):
                            search_meta["sources"].append(b_src)
                    for b_k, b_v in (boost_meta.get("source_usage") or {}).items():
                        search_meta.setdefault("source_usage", {})[b_k] = b_v
                    for b_q in boost_meta.get("queries") or []:
                        if b_q not in search_meta.setdefault("queries", []):
                            search_meta["queries"].append(b_q)
                    indep_b, hist_b, amz_b = classify_evidence_domains(enriched_results)
                    search_meta["results"] = len(enriched_results)
                    search_meta["independent_priced_domains"] = indep_b
                    search_meta["history_priced_domains"] = hist_b
                    search_meta["amazon_priced_domains"] = amz_b
                    search_meta["has_amazon_history"] = hist_b > 0
                    search_meta["store_links"] = extract_store_links(
                        enriched_results,
                        is_amazon_deal=is_amz_deal,
                        max_links=5,
                        query_hint=(search_meta.get("queries") or [""])[-1],
                    )
                    compact_evidence = _format_compact_evidence(
                        enriched_results,
                        f"Q1 [{', '.join(search_meta['sources'])}]: {search_meta['queries'][-1]}",
                    )
                    try:
                        verdict2, used_model2 = evaluate_deal_with_pool(
                            client,
                            stage1_models,
                            state,
                            disabled_stage1,
                            bad_stage1,
                            source_label,
                            pseudo_post,
                            image_bytes,
                            final_url,
                            asin,
                            enriched_results,
                            search_meta,
                            cfg,
                            stage1_deadline,
                            strong_signal=strong_signal,
                            is_amazon_brand=is_amazon_brand,
                        )
                        if verdict2:
                            verdict = verdict2
                            used_model = used_model2
                            last_model = used_model2
                    except (RateLimitReached, TimeBudgetReached):
                        pass

        manual_cooldown_key = make_cooldown_key(final_url, asin)
        history_days = int(cfg.get("channel_history_days", DEFAULT_CHANNEL_HISTORY_DAYS) or DEFAULT_CHANNEL_HISTORY_DAYS)
        s1_promo_eur = to_float(verdict.get("preco_promo_eur"), 0.0)
        channel_hist_summary = summarize_channel_history(
            state,
            manual_cooldown_key,
            current_price_eur=s1_promo_eur,
            max_days=history_days,
        )

        stage1_passed = apply_median_gate(
            verdict,
            cfg,
            strong_signal=strong_signal,
            allow_contradiction_recovery=has_verifiers,
            is_amazon_deal=is_amz_deal,
            evidence_has_amazon_history=bool(search_meta.get("has_amazon_history")),
        )
        manual_eu_rescued = False
        manual_eu_offer: dict | None = None
        manual_eu_checked = False
        if not stage1_passed and is_amz_deal and asin:
            manual_eu_rescued, manual_eu_offer, manual_eu_checked = try_rescue_with_amazon_eu(
                http=http,
                verdict=verdict,
                asin=asin,
                final_url=final_url,
                cfg=cfg,
                provider_state=provider_state,
                state=state,
                search_meta=search_meta,
                strong_signal=strong_signal,
                is_amazon_deal=is_amz_deal,
                evidence_has_amazon_history=bool(search_meta.get("has_amazon_history")),
            )
            if manual_eu_rescued and manual_eu_offer:
                stage1_passed = True
                final_url = manual_eu_offer["url"]
                source_label = f"{source_label} (via {manual_eu_offer['store']})"
                compact_evidence = (
                    f"{compact_evidence}\n- {manual_eu_offer['store']} (TinyFetch verificado) | "
                    f"{manual_eu_offer['local_price_eur']:.2f} EUR "
                    f"(~{manual_eu_offer['est_total_eur']:.2f} EUR PT c/ IVA 23% e portes)"
                )[:3800]

        final_verdict = verdict
        final_approved = stage1_passed
        audit_status = "Não necessária (rejeitado na Etapa 1)"

        if stage1_passed and has_verifiers:
            cand = {
                "channel_name": source_label,
                "stage1_model": used_model,
                "strong_signal": strong_signal,
                "is_amazon_brand": is_amazon_brand,
                "is_amazon_deal": is_amz_deal,
                "post": pseudo_post,
                "final_url": final_url,
                "asin": asin,
                "cooldown_key": manual_cooldown_key,
                "stage1_verdict": dict(verdict),
                "compact_evidence": compact_evidence,
                "search_meta": search_meta,
                "channel_history_summary": channel_hist_summary,
                "amazon_eu_rescued": manual_eu_rescued,
                "amazon_eu_offer": manual_eu_offer if manual_eu_rescued else None,
                "amazon_eu_checked": manual_eu_checked,
            }
            reinforce_stage2_price_evidence(http, cand, provider_state, state, cfg)
            fetch_review_evidence(http, cand, provider_state, state, cfg)
            if is_priority_candidate(cand, cfg):
                chain = list(dict.fromkeys(priority_verifiers + standard_verifiers + fallback_verifiers))
            else:
                chain = list(dict.fromkeys((standard_verifiers + fallback_verifiers) or priority_verifiers))

            manual_img_cache = {pseudo_post["id"]: image_bytes} if image_bytes else {}
            res_by_id, v_status, _is_trans = verify_deals_with_pool(
                client,
                http,
                [cand],
                chain,
                fallback_set,
                state,
                cfg,
                disabled_verifiers,
                image_cache=manual_img_cache,
                track_metrics=False,
            )
            if pseudo_post["id"] in res_by_id:
                audited = res_by_id[pseudo_post["id"]]
                qual_ok = passes_quality_gate(audited, cfg)
                median_ok = apply_stage2_median_gate(audited, cand, cfg)
                if qual_ok and median_ok:
                    reconcile_audited_verdict(audited, cand, cfg)
                amz_ok = passes_amazon_reference_gate(audited, cand)
                final_approved = qual_ok and median_ok and should_notify(audited, cfg) and amz_ok
                if not audited.get("precos_mercado_encontrados") and verdict.get("precos_mercado_encontrados"):
                    audited["precos_mercado_encontrados"] = verdict["precos_mercado_encontrados"]
                final_verdict = audited
                audit_status = v_status
            else:
                audit_status = f"Preliminar Etapa 1 ({v_status})"
        elif stage1_passed:
            audit_status = "Etapa 1"

        final_promo_eur = to_float(final_verdict.get("preco_promo_eur"), 0.0) or s1_promo_eur
        if final_promo_eur > 0 and final_promo_eur != s1_promo_eur:
            channel_hist_summary = summarize_channel_history(
                state,
                manual_cooldown_key,
                current_price_eur=final_promo_eur,
                max_days=history_days,
            )
        if manual_cooldown_key and final_promo_eur > 0:
            record_channel_price(state, manual_cooldown_key, final_promo_eur, source_label)

        manual_alternatives = suggest_manual_alternatives(
            client=client,
            http=http,
            post_text=post_text,
            verdict=final_verdict,
            enriched_results=enriched_results,
            search_meta=search_meta,
            provider_state=provider_state,
            state=state,
            cfg=cfg,
            stage1_models=stage1_models,
            fallback_verifiers=fallback_verifiers,
            disabled_stage1=disabled_stage1,
            disabled_verifiers=disabled_verifiers,
            is_amazon_deal=is_amz_deal,
            image_bytes=image_bytes,
            final_url=final_url or deal_url,
            asin=asin,
            approved=final_approved,
            prechecked_amazon_eu=manual_eu_offer,
            amazon_eu_already_checked=manual_eu_checked,
            amazon_eu_rescued=(manual_eu_rescued and final_approved),
        )

        verify_store_links_before_send(http, search_meta, verdict=final_verdict, max_links=5)
        reply_html = format_manual_verdict_html(
            source_label=source_label,
            verdict=final_verdict,
            approved=final_approved,
            stage1_model=used_model,
            audit_status=audit_status,
            search_meta=search_meta,
            channel_history_summary=channel_hist_summary,
            alternatives=manual_alternatives,
            cfg=cfg,
        )
        send_telegram(
            http,
            html_text=reply_html,
            deal_url=final_url or deal_url,
            run_url=run_url,
            chat_id=chat_id,
            reply_to_message_id=msg_id,
        )
        log.info(
            "[Manual] Resposta enviada (aprovado=%s | %s): %s",
            final_approved,
            used_model,
            final_verdict.get("produto", "?"),
        )
        state["tg_update_offset"] = upd_id + 1

    return handled_evals


def main() -> None:
    run_start = time.monotonic()
    run_url = get_run_url()
    daily_log_handler: DailyRunLogHandler | None = None
    log_dir_env = os.environ.get("DAILY_LOG_DIR", "").strip() or DAILY_LOG_DIR
    delta_dir_env = os.environ.get("DAILY_LOG_DELTA_DIR", "").strip() or DAILY_LOG_DELTA_DIR
    if log_dir_env:
        try:
            default_tz = ZoneInfo("Europe/Lisbon")
        except ZoneInfoNotFoundError:
            default_tz = timezone.utc
        daily_log_handler = DailyRunLogHandler(
            Path(log_dir_env),
            Path(delta_dir_env) if delta_dir_env else None,
            tz=default_tz,
        )
        log.addHandler(daily_log_handler)

    try:
        _run_main(run_start, run_url, daily_log_handler)
    finally:
        if daily_log_handler is not None:
            daily_log_handler.flush()
            log.removeHandler(daily_log_handler)
            daily_log_handler.close()


def _run_main(
    run_start: float,
    run_url: str,
    daily_log_handler: DailyRunLogHandler | None = None,
) -> None:
    with httpx.Client(
        follow_redirects=True,
        headers=HEADERS,
        limits=httpx.Limits(keepalive_expiry=15.0),
    ) as http:
        if TEST_NOTIFY:
            test_html = (
                "✅ <b>Teste Monitor Ofertas</b>\n"
                "Ligação GitHub Actions → Canal Telegram operacional.\n\n"
                "As ofertas aprovadas serão publicadas aqui com imagem, resumo verificado, link para a publicação original e registo dos modelos utilizados."
            )
            send_telegram(
                http,
                html_text=test_html,
                deal_url="https://www.dezcontos.pt/",
                run_url=run_url,
            )
            log.info("Mensagem de teste publicada no Telegram.")
            return

        cfg = load_json(FILTERS_PATH, {})
        if daily_log_handler is not None:
            daily_log_handler.set_timezone(_get_daily_status_tz(cfg))
        channels = get_channels(cfg)
        state = load_json(
            SEEN_PATH,
            {
                "initialized_channels": [],
                "seen_ids": [],
                "alerted_items": {},
                "alerted_fingerprints": [],
                "evaluated_items": {},
                "evaluated_fingerprints": [],
                "pending_verify": {},
                "stage1_usage": {},
                "verifier_usage": {},
                "serpapi_usage": [],
                "search_usage": {},
                "search_provider_errors": {},
                "channel_activity": {},
                "daily_metrics": {},
                "channel_price_history": {},
                "dynamic_excludes": [],
                "watchlist": [],
                "recent_rejections": [],
                "exhausted_models": {},
                "tg_update_offset": 0,
                "last_daily_status_date": "",
            },
        )

        initialized_channels: list[str] = list(state.get("initialized_channels", []))
        if state.pop("initialized", False) and "bilbiamtengarsada" not in initialized_channels:
            initialized_channels.append("bilbiamtengarsada")
        state["initialized_channels"] = initialized_channels

        seen_set = set(state.get("seen_ids", []))
        alerted_items: dict = state.get("alerted_items", {})
        if not alerted_items and state.get("alerted_asins"):
            alerted_items = {f"asin:{k.upper()}": v for k, v in state["alerted_asins"].items()}
        state.pop("alerted_asins", None)

        alerted_fingerprints: list[dict] = state.get("alerted_fingerprints", [])
        if not isinstance(alerted_fingerprints, list):
            alerted_fingerprints = []
        evaluated_items: dict = state.get("evaluated_items", {})
        evaluated_fingerprints: list[dict] = state.get("evaluated_fingerprints", [])
        if not isinstance(evaluated_fingerprints, list):
            evaluated_fingerprints = []
        pending_verify: dict = state.get("pending_verify", {})
        verifier_usage: dict = state.get("verifier_usage", {})
        exhausted_models: dict = state.get("exhausted_models", {})

        alert_cooldown_s = cfg.get("item_cooldown_hours", cfg.get("asin_cooldown_hours", 24)) * 3600
        eval_cooldown_s = cfg.get("evaluated_cooldown_hours", 24) * 3600
        pending_max_s = to_float(cfg.get("pending_verify_max_hours", 2), 2.0) * 3600
        delay_s = to_float(cfg.get("request_delay_seconds", 5), 5.0)
        gemma_delay_s = to_float(cfg.get("gemma_delay_seconds", 15), 15.0)
        stage1_max_s = to_float(cfg.get("stage1_max_seconds", 300), 300.0)
        total_max_s = to_float(cfg.get("total_max_seconds", 480), 480.0)
        stage1_deadline = run_start + stage1_max_s
        total_deadline = run_start + max(stage1_max_s + 60.0, total_max_s)
        search_providers = get_search_providers(cfg)
        exa_search_type = str(cfg.get("exa_search_type", "auto")).strip().lower()

        stage1_models = get_stage1_models(cfg)
        default_stage1_model = stage1_models[0]
        priority_verifiers, standard_verifiers, fallback_verifiers = get_verifier_pools(cfg)
        has_verifiers = bool(priority_verifiers or standard_verifiers or fallback_verifiers)
        fallback_set = set(fallback_verifiers)

        maybe_send_daily_status(http, state, cfg, allow_catchup_only=True)

        now = time.time()
        day_start_ts = get_gemini_day_start_ts()
        drop_bypass_pct = to_float(cfg.get("price_drop_bypass_pct", 10), 10.0)
        alerted_items = {
            k: v
            for k, v in alerted_items.items()
            if (now - get_cooldown_entry(v)[0]) < alert_cooldown_s and not is_non_product_url_key(k)
        }
        evaluated_items = {
            k: v
            for k, v in evaluated_items.items()
            if (now - get_cooldown_entry(v)[0]) < eval_cooldown_s and not is_non_product_url_key(k)
        }
        alerted_fingerprints = [
            fp
            for fp in alerted_fingerprints
            if isinstance(fp, dict) and (now - to_float(fp.get("ts"), 0.0)) < alert_cooldown_s
        ][-MAX_FINGERPRINTS:]
        evaluated_fingerprints = [
            fp
            for fp in evaluated_fingerprints
            if isinstance(fp, dict) and (now - to_float(fp.get("ts"), 0.0)) < eval_cooldown_s
        ][-MAX_FINGERPRINTS:]
        pending_verify = {
            k: v
            for k, v in pending_verify.items()
            if (now - to_float(v.get("ts"), 0.0)) < pending_max_s
            and not is_cooldown_blocked(
                alerted_items,
                v.get("cooldown_key"),
                to_float((v.get("stage1_verdict") or {}).get("preco_promo_eur"), 0.0) or None,
                drop_pct=drop_bypass_pct,
            )[0]
        }
        verifier_usage = {
            m: [t for t in ts_list if to_float(t, 0.0) >= get_model_day_start_ts(m)]
            for m, ts_list in verifier_usage.items()
            if isinstance(ts_list, list)
        }
        exhausted_models = prune_exhausted_models(exhausted_models, now_ts=now)
        state["alerted_items"] = alerted_items
        state["alerted_fingerprints"] = alerted_fingerprints
        state["evaluated_items"] = evaluated_items
        state["evaluated_fingerprints"] = evaluated_fingerprints
        state["pending_verify"] = pending_verify
        utc_day_start = get_utc_day_start_ts()
        raw_serp_usage = state.get("serpapi_usage", [])
        serpapi_usage = (
            [t for t in raw_serp_usage if to_float(t, 0.0) >= utc_day_start]
            if isinstance(raw_serp_usage, list)
            else []
        )
        raw_s1_usage = state.get("stage1_usage")
        stage1_usage = (
            {
                m: [t for t in ts_list if to_float(t, 0.0) >= get_model_day_start_ts(m)]
                for m, ts_list in raw_s1_usage.items()
                if isinstance(ts_list, list)
            }
            if isinstance(raw_s1_usage, dict)
            else {}
        )
        state["stage1_usage"] = stage1_usage
        state["verifier_usage"] = verifier_usage
        state["serpapi_usage"] = serpapi_usage
        history_days = int(cfg.get("channel_history_days", DEFAULT_CHANNEL_HISTORY_DAYS) or DEFAULT_CHANNEL_HISTORY_DAYS)
        state["search_usage"] = prune_search_usage(state.get("search_usage"))
        state["channel_activity"] = prune_channel_activity(state.get("channel_activity"), cfg=cfg)
        state["daily_metrics"] = prune_daily_metrics(state.get("daily_metrics"), cfg=cfg)
        state["search_provider_errors"] = prune_search_provider_errors(
            state.get("search_provider_errors"),
            day_start_ts=utc_day_start,
        )
        state["channel_price_history"] = prune_channel_price_history(
            state.get("channel_price_history"),
            max_days=history_days,
            now_ts=now,
        )
        if not isinstance(state.get("dynamic_excludes"), list):
            state["dynamic_excludes"] = []
        if not isinstance(state.get("watchlist"), list):
            state["watchlist"] = []
        if not isinstance(state.get("recent_rejections"), list):
            state["recent_rejections"] = []
        else:
            state["recent_rejections"] = state["recent_rejections"][-MAX_RECENT_REJECTIONS:]
        state["exhausted_models"] = exhausted_models

        pending_candidates: list[dict] = list(pending_verify.values())
        available_stage1 = [m for m in stage1_models if not is_model_blocked(exhausted_models, m)]
        has_manual_polling = bool(get_allowed_admin_ids(cfg))
        if not available_stage1 and not pending_candidates and not has_manual_polling:
            log.warning(
                "Todos os modelos da Etapa 1 esgotados hoje (%s) — pausa automática até às 08:00.",
                ", ".join(stage1_models),
            )
            save_state(state)
            return

        gemini_timeout_ms = max(15, int(to_float(cfg.get("gemini_timeout_seconds", 45), 45.0))) * 1000
        client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(timeout=gemini_timeout_ms),
        )
        provider_state = {
            "tinysearch": {"disabled": not bool(TINYSEARCH_API_KEY)},
            "tinyfetch": {"disabled": not bool(TINYSEARCH_API_KEY)},
            "tavily": {"disabled": not bool(TAVILY_API_KEY)},
            "exa": {"disabled": not bool(EXA_API_KEY)},
            "serpapi": {"disabled": not bool(SERPAPI_API_KEY)},
            "vinted": {"disabled": not bool(APIFY_API_TOKEN)},
            "ddgs": {"disabled": False},
        }
        if "tinysearch" in search_providers and provider_state["tinysearch"]["disabled"]:
            log.info("TINYSEARCH_API_KEY não configurada — provider 'tinysearch' ignorado.")
        if "tavily" in search_providers and provider_state["tavily"]["disabled"]:
            log.info("TAVILY_API_KEY não configurada — provider 'tavily' ignorado.")
        if "exa" in search_providers and provider_state["exa"]["disabled"]:
            log.info("EXA_API_KEY não configurada — provider 'exa' ignorado.")
        if provider_state["serpapi"]["disabled"]:
            log.info("SERPAPI_API_KEY não configurada — reforço Google Shopping desativado.")
        for ps_key, err_key in (
            ("tinysearch", "tinysearch"),
            ("tinyfetch", "tinyfetch"),
            ("tavily", "tavily"),
            ("exa", "exa"),
            ("serpapi", "google_shopping"),
            ("vinted", "vinted"),
        ):
            if not provider_state[ps_key]["disabled"] and is_search_provider_blocked(
                state, err_key, day_start_ts=utc_day_start
            ):
                provider_state[ps_key]["disabled"] = True
                b_reason = str((state.get("search_provider_errors") or {}).get(err_key, {}).get("reason") or "limite")
                log.info(
                    "Provider '%s' em pausa até às 00:00 UTC (%s) — a saltar nesta execução.",
                    err_key,
                    b_reason,
                )
        all_verifiers = priority_verifiers + standard_verifiers + fallback_verifiers
        for ext_p, ext_meta in EXTERNAL_LLM_PROVIDERS.items():
            if any(get_external_llm_provider(m) == ext_p for m in all_verifiers) and not get_external_llm_api_key(ext_p):
                log.info(
                    "%s não configurada — modelos '%s:*' ignorados na 2.ª auditoria.",
                    ext_meta["env_name"],
                    ext_p,
                )

        if pending_candidates:
            log.info("Recuperados %d candidato(s) adiado(s) para 2.ª auditoria.", len(pending_candidates))
        evaluated_count = 0
        last_stage1_model = ""
        disabled_stage1: set[str] = set()
        bad_stage1: set[str] = set()
        image_cache: dict[str, bytes] = {}

        try:
            if has_manual_polling:
                manual_count = process_manual_messages(
                    client=client,
                    http=http,
                    state=state,
                    cfg=cfg,
                    provider_state=provider_state,
                    search_providers=search_providers,
                    exa_search_type=exa_search_type,
                    stage1_models=stage1_models,
                    priority_verifiers=priority_verifiers,
                    standard_verifiers=standard_verifiers,
                    fallback_verifiers=fallback_verifiers,
                    fallback_set=fallback_set,
                    disabled_stage1=disabled_stage1,
                    bad_stage1=bad_stage1,
                    stage1_deadline=stage1_deadline,
                    run_url=run_url,
                )
                evaluated_count += manual_count

            if not available_stage1:
                log.warning("Etapa 1 em pausa (modelos esgotados hoje) — a correr apenas 2.ª auditoria.")
            else:
                try:
                    for ch in channels:
                        slug = ch["slug"].strip().lstrip("@")
                        ch_name = ch.get("name", slug)

                        try:
                            posts = fetch_posts(http, ch)
                        except Exception as exc:
                            log.warning("Falha ao ler canal %s (%s): %s", ch_name, slug, exc)
                            continue

                        log.info("[%s] Encontradas %d publicações na pré-visualização.", ch_name, len(posts))

                        if slug not in initialized_channels:
                            for p in posts:
                                if p["id"] not in seen_set:
                                    state["seen_ids"].append(p["id"])
                                    seen_set.add(p["id"])
                            initialized_channels.append(slug)
                            state["initialized_channels"] = initialized_channels
                            log.info("[%s] Canal inicializado com %d posts.", ch_name, len(posts))
                            continue

                        new_posts = [p for p in posts if p["id"] not in seen_set]
                        if not new_posts:
                            log.info("[%s] Sem novas publicações.", ch_name)
                            continue

                        for post in new_posts:
                            if not passes_local_filter(post["text"], ch, state.get("dynamic_excludes")):
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_local", cfg=cfg)
                                log.info("[%s] Ignorado (filtro local): %s", ch_name, post["id"])
                                continue

                            wl_match = find_watchlist_match(post["text"], state.get("watchlist"))
                            strong_signal = has_strong_signal(post["text"], cfg)
                            is_amazon_brand = is_amazon_own_brand(post["text"])
                            if is_amazon_brand and not strong_signal and not wl_match:
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_local", cfg=cfg)
                                log.info(
                                    "[%s] Ignorado (marca exclusiva Amazon sem sinal forte): %s",
                                    ch_name,
                                    post["id"],
                                )
                                continue

                            if is_excluded_url(post["url"], ch):
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_local", cfg=cfg)
                                log.info("[%s] Ignorado (URL excluído): %s", ch_name, post["id"])
                                continue

                            final_url, asin = resolve_final_url(http, post["url"])
                            if is_excluded_url(final_url, ch):
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_local", cfg=cfg)
                                log.info("[%s] Ignorado (URL resolvido excluído): %s", ch_name, post["id"])
                                continue

                            cooldown_key = make_cooldown_key(final_url, asin)
                            post_price = extract_promo_price_eur(post["text"])

                            alert_blocked, prev_alert_p = is_cooldown_blocked(
                                alerted_items,
                                cooldown_key,
                                post_price,
                                drop_pct=drop_bypass_pct,
                                allow_extreme_drop=strong_signal,
                            )
                            if alert_blocked:
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_dup", cfg=cfg)
                                log.info("[%s] Ignorado (cooldown alerta %s): %s", ch_name, cooldown_key, post["id"])
                                continue
                            if cooldown_key and cooldown_key in alerted_items and prev_alert_p and post_price:
                                log.info(
                                    "[%s] Cooldown alerta levantado por baixa de preço (%s: %.2f -> %.2f EUR): %s",
                                    ch_name,
                                    cooldown_key,
                                    prev_alert_p,
                                    post_price,
                                    post["id"],
                                )

                            eval_blocked, prev_eval_p = is_cooldown_blocked(
                                evaluated_items,
                                cooldown_key,
                                post_price,
                                drop_pct=drop_bypass_pct,
                                allow_extreme_drop=strong_signal,
                            )
                            if eval_blocked:
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_dup", cfg=cfg)
                                log.info("[%s] Ignorado (já avaliado %s): %s", ch_name, cooldown_key, post["id"])
                                continue
                            if cooldown_key and cooldown_key in evaluated_items and prev_eval_p and post_price:
                                log.info(
                                    "[%s] Cooldown avaliação levantado por baixa de preço (%s: %.2f -> %.2f EUR): %s",
                                    ch_name,
                                    cooldown_key,
                                    prev_eval_p,
                                    post_price,
                                    post["id"],
                                )

                            fp = extract_product_fingerprint(post["text"])
                            dup_fp = (
                                find_duplicate_fingerprint(fp, evaluated_fingerprints)
                                or find_duplicate_fingerprint(fp, alerted_fingerprints)
                            )
                            if dup_fp:
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_dup", cfg=cfg)
                                if cooldown_key:
                                    state["evaluated_items"][cooldown_key] = make_cooldown_entry(time.time(), post_price)
                                log.info(
                                    "[%s] Ignorado (duplicado entre canais — já avaliado em %s / %s): %s",
                                    ch_name,
                                    dup_fp.get("channel", "?"),
                                    dup_fp.get("post_id", "?"),
                                    post["id"],
                                )
                                continue

                            next_model = next(
                                (
                                    m
                                    for m in stage1_models
                                    if m not in disabled_stage1
                                    and not is_model_blocked(exhausted_models, m)
                                ),
                                None,
                            )
                            if not next_model:
                                raise RateLimitReached("Sem modelos disponíveis na Etapa 1")

                            needed_delay = 0.0
                            if evaluated_count > 0:
                                needed_delay = (
                                    max(delay_s, gemma_delay_s)
                                    if is_gemma_model(next_model) or is_gemma_model(last_stage1_model)
                                    else delay_s
                                )

                            if (time.monotonic() + needed_delay) >= stage1_deadline:
                                elapsed_run = int(time.monotonic() - run_start)
                                raise TimeBudgetReached(
                                    f"Limite de tempo da Etapa 1 atingido ({elapsed_run}s/{int(stage1_max_s)}s)"
                                )

                            signal_tag = ", sinal_forte=sim" if strong_signal else ""
                            amz_tag = ", marca_amazon=sim" if is_amazon_brand else ""
                            log.info(
                                "[%s] A avaliar %s (ASIN=%s, modelo=%s%s%s)...",
                                ch_name,
                                post["id"],
                                asin or "-",
                                next_model,
                                signal_tag,
                                amz_tag,
                            )

                            is_amz_deal = is_amazon_deal_context(final_url, asin, post["text"])
                            enriched_results, compact_evidence, search_meta = run_web_search(
                                http,
                                post["text"],
                                provider_state,
                                search_providers=search_providers,
                                exa_search_type=exa_search_type,
                                asin=asin,
                                is_amazon_brand=is_amazon_brand,
                                is_amazon_deal=is_amz_deal,
                                state=state,
                                cfg=cfg,
                                allow_serpapi=((strong_signal or bool(wl_match)) and not is_amazon_brand),
                            )
                            if search_meta["results"] == 0:
                                if search_meta.get("had_error"):
                                    log.warning(
                                        "[%s] Erro na pesquisa web para %s — fica para a próxima execução.",
                                        ch_name,
                                        post["id"],
                                    )
                                    continue
                                state["seen_ids"].append(post["id"])
                                seen_set.add(post["id"])
                                increment_channel_activity(state, slug, cfg=cfg, seen=1)
                                increment_daily_metric(state, "rej_no_sources", cfg=cfg)
                                if cooldown_key:
                                    state["evaluated_items"][cooldown_key] = make_cooldown_entry(time.time(), post_price)
                                if len(fp.get("tokens", [])) >= 3:
                                    evaluated_fingerprints.append(
                                        {
                                            **fp,
                                            "ts": time.time(),
                                            "channel": ch_name,
                                            "post_id": post["id"],
                                        }
                                    )
                                log.info(
                                    "[%s] Ignorado (sem resultados externos na pesquisa web): %s",
                                    ch_name,
                                    post["id"],
                                )
                                continue

                            if needed_delay > 0:
                                time.sleep(needed_delay)

                            image_bytes = fetch_image_bytes(http, post["image_url"])
                            if image_bytes:
                                image_cache[post["id"]] = image_bytes

                            verdict, used_model = evaluate_deal_with_pool(
                                client,
                                stage1_models,
                                state,
                                disabled_stage1,
                                bad_stage1,
                                ch_name,
                                post,
                                image_bytes,
                                final_url,
                                asin,
                                enriched_results,
                                search_meta,
                                cfg,
                                stage1_deadline,
                                strong_signal=strong_signal,
                                is_amazon_brand=is_amazon_brand,
                            )
                            evaluated_count += 1
                            last_stage1_model = used_model

                            s1_promo_eur = to_float(verdict.get("preco_promo_eur"), 0.0)
                            eff_price = s1_promo_eur if s1_promo_eur > 0 else post_price
                            if not wl_match and verdict.get("produto"):
                                wl_match = find_watchlist_match(str(verdict.get("produto")), state.get("watchlist"))

                            state["seen_ids"].append(post["id"])
                            seen_set.add(post["id"])
                            increment_channel_activity(state, slug, cfg=cfg, seen=1, evaluated=1)
                            if cooldown_key:
                                state["evaluated_items"][cooldown_key] = make_cooldown_entry(time.time(), eff_price)
                            if len(fp.get("tokens", [])) >= 3:
                                fp_rec = dict(fp)
                                if eff_price and eff_price > 0:
                                    fp_rec["price"] = round(eff_price, 2)
                                evaluated_fingerprints.append(
                                    {
                                        **fp_rec,
                                        "ts": time.time(),
                                        "channel": ch_name,
                                        "post_id": post["id"],
                                    }
                                )

                            channel_hist_summary = summarize_channel_history(
                                state,
                                cooldown_key,
                                current_price_eur=s1_promo_eur,
                                max_days=history_days,
                            )
                            if cooldown_key and s1_promo_eur > 0:
                                record_channel_price(state, cooldown_key, s1_promo_eur, ch_name)

                            stage1_ok = apply_median_gate(
                                verdict,
                                cfg,
                                strong_signal=strong_signal,
                                allow_contradiction_recovery=has_verifiers,
                                is_amazon_deal=is_amz_deal,
                                evidence_has_amazon_history=bool(search_meta.get("has_amazon_history")),
                                watchlist_match=wl_match,
                                allow_single_source_private=bool(cfg.get("single_source_private_enabled", False)),
                            )
                            eu_rescued = False
                            eu_offer_res: dict | None = None
                            eu_checked_s1 = False
                            if not stage1_ok and is_amz_deal and asin:
                                eu_rescued, eu_offer_res, eu_checked_s1 = try_rescue_with_amazon_eu(
                                    http=http,
                                    verdict=verdict,
                                    asin=asin,
                                    final_url=final_url,
                                    cfg=cfg,
                                    provider_state=provider_state,
                                    state=state,
                                    search_meta=search_meta,
                                    strong_signal=strong_signal,
                                    is_amazon_deal=is_amz_deal,
                                    evidence_has_amazon_history=bool(search_meta.get("has_amazon_history")),
                                )
                                if eu_rescued and eu_offer_res:
                                    stage1_ok = True
                                    final_url = eu_offer_res["url"]
                                    compact_evidence = (
                                        f"{compact_evidence}\n- {eu_offer_res['store']} (TinyFetch verificado) | "
                                        f"{eu_offer_res['local_price_eur']:.2f} EUR "
                                        f"(~{eu_offer_res['est_total_eur']:.2f} EUR PT c/ IVA 23% e portes)"
                                    )[:3800]

                            if stage1_ok:
                                increment_daily_metric(state, "e1_candidates", cfg=cfg)
                                cand = {
                                    "channel_name": ch_name,
                                    "channel_slug": slug,
                                    "stage1_model": used_model,
                                    "strong_signal": strong_signal,
                                    "is_amazon_brand": is_amazon_brand,
                                    "is_amazon_deal": is_amz_deal,
                                    "watchlist_match": dict(wl_match) if isinstance(wl_match, dict) else None,
                                    "post": {
                                        "id": post["id"],
                                        "text": post["text"],
                                        "url": post["url"],
                                        "image_url": post["image_url"],
                                        "tg_url": post["tg_url"],
                                    },
                                    "final_url": final_url,
                                    "asin": asin,
                                    "cooldown_key": cooldown_key,
                                    "stage1_verdict": dict(verdict),
                                    "compact_evidence": compact_evidence,
                                    "search_meta": search_meta,
                                    "channel_history_summary": channel_hist_summary,
                                    "amazon_eu_rescued": eu_rescued,
                                    "amazon_eu_offer": eu_offer_res if eu_rescued else None,
                                    "amazon_eu_checked": eu_checked_s1,
                                    "retries": 0,
                                    "ts": time.time(),
                                }
                                if has_verifiers:
                                    pending_candidates.append(cand)
                                    rec_tag = " [recuperado de contradição]" if verdict.get("recovered_from_contradiction") else ""
                                    eu_tag = f" [resgatado {eu_offer_res['store']}]" if (eu_rescued and eu_offer_res) else ""
                                    wl_tag = " [watchlist]" if wl_match else ""
                                    ss_tag = " [1 fonte -> privado/reforço]" if verdict.get("single_source_private") else ""
                                    log.info(
                                        "[%s] Candidato aprovado no crivo Python (%s EUR vs mediana %s EUR, -%s%%, %s)%s%s%s%s -> fila 2.ª auditoria.",
                                        ch_name,
                                        verdict.get("preco_promo_eur"),
                                        verdict.get("preco_mercado_habitual_eur"),
                                        verdict.get("desconto_real_pct"),
                                        used_model,
                                        rec_tag,
                                        eu_tag,
                                        wl_tag,
                                        ss_tag,
                                    )
                                else:
                                    dup_reason = find_alerted_duplicate(cand, verdict, state, cfg)
                                    if dup_reason:
                                        increment_daily_metric(state, "rej_dup", cfg=cfg)
                                        log.info(
                                            "[%s] Ignorado antes do Telegram (duplicado de %s): %s",
                                            ch_name,
                                            dup_reason,
                                            verdict.get("produto", post["id"]),
                                        )
                                    else:
                                        if verdict.get("single_source_private"):
                                            if send_single_source_alert(
                                                http, cand, verdict, f"Etapa 1 ({used_model})", used_model, run_url, image_cache, cfg
                                            ):
                                                increment_daily_metric(state, "ss_private_sent", cfg=cfg)
                                        elif not verdict.get("watchlist_only"):
                                            if not cand.get("amazon_eu_checked") and not cand.get("amazon_eu_rescued") and asin:
                                                eu_alt = check_amazon_eu_cheaper(
                                                    http=http,
                                                    asin=asin,
                                                    current_promo_eur=to_float(verdict.get("preco_promo_eur"), 0.0),
                                                    final_url=final_url,
                                                    product_label=str(verdict.get("produto") or ""),
                                                    condicoes=str(verdict.get("condicoes") or ""),
                                                    provider_state=provider_state,
                                                    state=state,
                                                    cfg=cfg,
                                                    search_meta=search_meta,
                                                    market_eur=to_float(verdict.get("preco_mercado_habitual_eur"), 0.0),
                                                )
                                                cand["amazon_eu_checked"] = True
                                                if eu_alt:
                                                    cand["amazon_eu_alt"] = eu_alt
                                            was_super = send_deal_alert(
                                                http, cand, verdict, f"Etapa 1 ({used_model})", used_model, run_url, image_cache, cfg=cfg
                                            )
                                            increment_channel_activity(
                                                state,
                                                slug,
                                                cfg=cfg,
                                                published=1,
                                                super_published=(1 if was_super else 0),
                                            )
                                        if wl_match and should_notify_watchlist(verdict, wl_match, cfg):
                                            send_watchlist_alert(
                                                http, cand, verdict, wl_match, f"Etapa 1 ({used_model})", used_model, run_url, cfg
                                            )
                                        record_alerted(cand, verdict, state)
                            else:
                                increment_daily_metric(state, classify_rejection_reason(verdict), cfg=cfg)
                                record_recent_rejection(
                                    state,
                                    ch_name,
                                    post["id"],
                                    verdict,
                                    f"Etapa 1 ({used_model})",
                                    final_url or post.get("tg_url", ""),
                                )
                                log.info(
                                    "[%s] Rejeitado (%s | %s): %s — %s",
                                    ch_name,
                                    used_model,
                                    verdict.get("confianca", "?"),
                                    verdict.get("produto", "?"),
                                    verdict.get("justificacao", ""),
                                )
                except (RateLimitReached, TimeBudgetReached) as exc:
                    log.warning("%s — progresso guardado; restantes posts ficam para a próxima execução.", exc)

            if has_verifiers and pending_candidates:
                disabled_verifiers: set[str] = set()
                priority_group = [c for c in pending_candidates if is_priority_candidate(c, cfg)]
                standard_group = [c for c in pending_candidates if not is_priority_candidate(c, cfg)]

                if priority_group:
                    prio_chain = list(dict.fromkeys(priority_verifiers + standard_verifiers + fallback_verifiers))
                    process_verify_group(
                        client, http, priority_group, prio_chain, fallback_set,
                        state, cfg, disabled_verifiers, default_stage1_model, run_url, image_cache,
                        provider_state=provider_state,
                        verify_deadline=total_deadline,
                    )
                if standard_group:
                    std_chain = list(dict.fromkeys((standard_verifiers + fallback_verifiers) or priority_verifiers))
                    process_verify_group(
                        client, http, standard_group, std_chain, fallback_set,
                        state, cfg, disabled_verifiers, default_stage1_model, run_url, image_cache,
                        provider_state=provider_state,
                        verify_deadline=total_deadline,
                    )

            maybe_send_daily_status(http, state, cfg, allow_catchup_only=False)
        except FatalAPIError as exc:
            log.error("%s", exc)
            try:
                err_html = (
                    "⚠️ <b>Erro crítico: Monitor Ofertas</b>\n"
                    f"<code>{html.escape(str(exc)[:400])}</code>"
                )
                send_telegram(
                    http,
                    html_text=err_html,
                    deal_url=run_url,
                    is_error=True,
                )
            except Exception as notify_exc:
                log.warning("Falha ao enviar alerta de erro via Telegram: %s", notify_exc)
            raise SystemExit(1) from exc
        finally:
            save_state(state)


if __name__ == "__main__":
    main()
