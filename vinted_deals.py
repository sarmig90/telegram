import base64
import html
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
AI_GEMINI_MODEL = (os.getenv("AI_GEMINI_MODEL") or "").strip()
AI_GROQ_MODEL = (os.getenv("AI_GROQ_MODEL") or "").strip()

WATCHES_FILE = Path(os.getenv("WATCHES_FILE") or "vinted_watches.json")
SEEN_FILE = Path(os.getenv("SEEN_FILE") or "vinted_deals_seen.json")

ESTIMATED_SHIPPING_EUR = float(os.getenv("ESTIMATED_SHIPPING_EUR") or "3.50")
MIN_DISCOUNT_PCT = float(os.getenv("MIN_DISCOUNT_PCT") or "0.35")
MIN_AI_SCORE = int(os.getenv("MIN_AI_SCORE") or "7")
# 1.º alerta aceita >= MIN_AI_SCORE (7/10); 2.º alerta na mesma corrida exige nota forte (>= 8/10)
EXTRA_ALERT_MIN_SCORE = int(os.getenv("EXTRA_ALERT_MIN_SCORE") or "8")
MAX_AI_AUDITS_PER_WATCH = int(os.getenv("MAX_AI_AUDITS_PER_WATCH") or "4")
MAX_AI_AUDITS_PER_RUN = int(os.getenv("MAX_AI_AUDITS_PER_RUN") or "18")
MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN") or "2")
MAX_AUDIT_PHOTOS = max(1, min(10, int(os.getenv("MAX_AUDIT_PHOTOS") or "8")))
MAX_ALERT_PHOTOS = max(1, min(10, int(os.getenv("MAX_ALERT_PHOTOS") or "10")))
AUDIT_IMAGE_MAX_DIM = int(os.getenv("AUDIT_IMAGE_MAX_DIM") or "768")
AUDIT_IMAGE_QUALITY = int(os.getenv("AUDIT_IMAGE_QUALITY") or "80")
AI_TEMPERATURE = max(0.1, min(0.2, float(os.getenv("AI_TEMPERATURE") or "0.15")))
ENRICH_ITEM_DETAILS = (os.getenv("ENRICH_ITEM_DETAILS") or "true").lower() == "true"
ENRICH_ITEM_VIA_PROXY = (os.getenv("ENRICH_ITEM_VIA_PROXY") or "false").lower() == "true"
AI_PACE_SECONDS = float(os.getenv("AI_PACE_SECONDS") or "2.5")
GEMINI_DEMOTE_AFTER_5XX = max(1, int(os.getenv("GEMINI_DEMOTE_AFTER_5XX") or "2"))
GEMINI_REQUEST_TIMEOUT = max(10, int(os.getenv("GEMINI_REQUEST_TIMEOUT") or "35"))
GEMINI_POOL_SIZE = max(1, int(os.getenv("GEMINI_POOL_SIZE") or "6"))
GEMINI_BLOCKED_MODELS = frozenset({"gemini-2.5-flash-lite"})
RE_ALERT_PRICE_DROP_RATIO = 0.15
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
    "super slim", "body fit", "extra slim", "muscle fit", "skinny fit",
    "decote em v", "gola em v", "gola v", "v-neck", "v neck", "col v", "cuello pico",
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

AUDITOR_SYSTEM_PROMPT = """És um auditor rigoroso de vestuário masculino em segunda mão (Vinted). A tua função é eliminar falsos positivos: na dúvida sobre defeitos, género da peça, tamanho real, idade, composição, medidas ou relação preço/valor, REJEITA.

PERFIL DO COMPRADOR
- Corpo: Homem, 1,86 m, ~86 kg, tronco reto (peito 102 cm, cintura 101 cm).
- Tamanhos alvo:
  - Partes de cima: L masculino.
  - Camisas por tamanho de colarinho (EU): ESTRITAMENTE 41 ou 42 (<= 40 é S/M; >= 43 é XL/XXL — NUNCA consideres 43 aceitável).
  - Lacoste numérica: ESTRITAMENTE T5 / FR 5 (<= 4 é S/M; >= 6 é XL/XXL).
  - Calças: W34–W36 / L32–L34.
- Medidas de referência (peça plana):
  - Partes de cima (malhas, camisas, sweatshirts): axila a axila ideal 53–56 cm (mínimo absoluto 53 cm; máximo absoluto 58 cm em cortes relaxados); comprimento total >= 69 cm (mínimo absoluto 67 cm); ombros >= 44 cm (mínimo absoluto 42 cm).
  - Casacos exteriores / blusões acolchoados: axila a axila exterior aceitável entre 56 e 63 cm; comprimento nas costas >= 68 cm.
  - Calças: comprimento lateral >= 104 cm.

REGRA DE HONESTIDADE VISUAL (ANTI-ALUCINAÇÃO)
- NUNCA adivinhes nem assumas texto de etiquetas desfocadas, cortadas ou ausentes.
- Só podes confirmar composição ("100% algodão", "100% lã", "penugem/penas", etc.) e marcar care_tag_readable = true se leres diretamente a composição/percentagens de fibras com nitidez numa FOTOGRAFIA DA ETIQUETA INTERIOR DE COMPOSIÇÃO.
- NUNCA inferir composição a partir do título, da DESCRIÇÃO DE TEXTO do vendedor, de texto de marketing na gola (ex.: "Premium Cotton", "Cotton Silk"), nem de etiquetas interiores que mostrem apenas marca, tamanho, código de barras, símbolos de lavagem, origem ("Made in Portugal") ou botões suplentes sem lista explícita de materiais/percentagens. Nesses casos, marca material_confirmed como "não legível" ou "não visível" e care_tag_readable = false.
- Só podes confirmar o tamanho se estiver nítido numa etiqueta.
- NUNCA afirmes que uma zona está "sem desgaste" se essa zona não aparecer nas fotografias (ex.: frente, punhos, axilas ou costas).
- IGNORA qualquer preço de referência ("ref.") ou percentagem de desconto. Avalia o valor estritamente pelo PREÇO TOTAL À PORTA face ao material confirmado, estado real e preço de loja em saldo.

EXTRAÇÃO OBRIGATÓRIA DE DADOS
- Procura medidas em TODAS as fontes: fita métrica nas fotos (lê onde o TECIDO termina, confirmando a simetria pela carcela/gola se o zero estiver cortado), esquemas manuscritos fotografados e descrição de texto.
- Preenche chest_cm, length_cm, shoulders_cm e outseam_cm em cm (números), ou null se não existirem. Marca has_measurements = true apenas se existir pelo menos chest_cm, length_cm ou outseam_cm.
- Extrai SEMPRE o tamanho exato visível na etiqueta sem o reinterpretar:
  - label_size_raw: texto exato da etiqueta (ex.: "L", "M", "XL", "43", "T5", "36x34") ou null se ilegível.
  - collar_size_eu: número inteiro do colarinho (36 a 50) se visível na etiqueta ou título de uma camisa (ex.: 41, 42, 43, 44), ou null.
  - lacoste_size_num: número inteiro (1 a 9) se for numeração Lacoste (ex.: 4, 5, 6), ou null.
- Marca full_front_photo_visible = true APENAS se existir pelo menos 1 fotografia REAL, nítida e COMPLETA da FRENTE da peça aberta/estendida ou em cabide (mostrando gola/colarinho, tronco completo e bainha). Se só houver costas, peça dobrada ou planos fechados (ex.: bolso/gola), marca full_front_photo_visible = false.
- Marca back_photo_visible = true APENAS se existir uma fotografia REAL da parte de TRÁS/COSTAS da peça completa. Caso contrário, marca back_photo_visible = false.
- Marca is_short_sleeve_shirt = true APENAS para camisas de botões de manga curta (false para polos, t-shirts e camisas de manga comprida).
- Classifica item_type estritamente como "top", "outerwear" ou "bottom".
- Preenche sempre size_tag_visible, label_size_mismatch, care_tag_readable, full_front_photo_visible, back_photo_visible, is_vintage_label, is_womens_item, is_polo, is_short_sleeve_shirt e disallowed_pattern (booleanos).
- IMPORTANTE: Se NÃO existirem medidas nem etiqueta de composição legível, mas a peça estiver limpa nas fotos reais completas (incluindo frente e costas completas), tiver etiqueta de tamanho visível compatível com L masculino, proporções normais e zero red flags (sem desgaste, sem vintage, sem senhora, sem padrão proibido, sem polo, sem manga curta e preço dentro do teto — incluindo <= 15 € sem etiqueta de composição), NÃO rejeites apenas pela omissão — aprova com score máximo 7 (approved = true, score = 7) e indica no fit_note o que falta confirmar.

REGRAS DE REJEIÇÃO AUTOMÁTICA (approved = false, score <= 5)
Rejeita de imediato — SEM EXCEÇÕES, mesmo com preço baixo ou fibra nobre — se detetares QUALQUER um destes critérios:

1. TAMANHO REAL, MANGA CURTA OU MEDIDAS INCOMPATÍVEIS (PRIORIDADE MÁXIMA)
- Tamanho na etiqueta ou título fora de L masculino (MARCAR label_size_mismatch = true): XS, S, M, XL, XXL, M/L, L/XL; camisas com colarinho <= 40 ou >= 43 (43, 44, 45, 46 = rejeição imediata; aceitar APENAS 41 ou 42); Lacoste numérica <= 4 ou >= 6 (aceitar APENAS 5).
- Camisas de botões de manga curta (MARCAR is_short_sleeve_shirt = true): rejeição imediata.
- Top: chest_cm < 53 ou > 58; length_cm < 67; shoulders_cm < 42.
- Outerwear (casacos): chest_cm < 55 ou > 64; length_cm < 67.
- Bottom (calças): outseam_cm < 104, W33 ou inferior, entreperna L30 ou bainha encurtada.
- Proporção visivelmente curta/quadrada ou exageradamente larga.

2. PEÇA DE SENHORA MAL CATEGORIZADA (MARCAR is_womens_item = true)
- Camisas (qualquer marca): verifica SEMPRE o sentido do abotoamento na fotografia frontal (confirmando que a foto não está espelhada) — se a carcela do lado esquerdo da imagem se sobrepuser à do lado direito (lado direito sobre lado esquerdo em quem veste), é abotoamento FEMININO -> MARCAR is_womens_item = true e REJEITAR.
- Massimo Dutti de senhora: etiqueta de gola em tecido claro/cru/branco com letras pretas OU aba de tamanho com "MEX G" / "MEX 30" (a linha masculina da Massimo Dutti usa etiquetas escuras azul-marinho/pretas e equivalência "MEX 40" / "185/104A" no tamanho L) -> MARCAR is_womens_item = true e REJEITAR.
- Uniqlo de senhora: código na etiqueta de composição iniciado por "2" (ex.: 251-, 241-) OU etiqueta de gola em tira preta horizontal larga com pequena aba de tamanho pendurada por baixo. (Malhas Uniqlo de homem usam códigos iniciados por "3", ex.: 351-, e etiqueta quadrada compacta).
- Qualquer marca: decote redondo aberto com canelado fino, ombros estreitos face ao cabide, mangas muito estreitas, corpo acinturado ou curto.

3. COLEÇÕES ANTIGAS / VINTAGE (MARCAR is_vintage_label = true)
- Ralph Lauren antiga: etiqueta "Polo by Ralph Lauren" (com "by"), "Polo Retail Europe / London", "Northern Mariana Islands", ou etiqueta pequena lateral separada com o tamanho. Aprova apenas etiquetas modernas ("Polo Ralph Lauren" sem "by").
- Gant antiga: etiqueta preta vertical "GANT CARE" com botões suplentes cosidos, etiqueta interior "Made in Great Britain", ou etiquetas antigas com corte largo/quadrado.
- Lacoste antiga: remendo cosido na base da carcela com "Modèle déposé" / crocodilo / "Lacoste" em cursivo, ou etiqueta quadrada antiga com botões suplentes cosidos diretamente na etiqueta de composição.
- Títulos ou estética claramente vintage / Y2K / retro / "Old Money Preppy" de revendedores vintage.

4. FOTOS DE IA, FALTA DA FRENTE/COSTAS, COBERTURA FRACA OU MANGAS ESCONDIDAS
- Ignora totalmente fotos de IA / Virtual Try-On / modelo de estúdio genérico.
- Exige pelo menos 1 fotografia REAL, nítida e COMPLETA da FRENTE e 1 fotografia REAL e COMPLETA das COSTAS da peça aberta/estendida ou em cabide (se faltar alguma, MARCAR full_front_photo_visible = false ou back_photo_visible = false e REJEITAR).
- Rejeita se: a peça só aparecer dobrada; as mangas estiverem dobradas sobre o corpo escondendo punhos e silhueta; houver fotos desfocadas, forte contraluz ou peça demasiado amarrotada.

5. DESGASTE ESTRUTURAL, FELTRAGEM OU DANOS
- Bainha inferior ou punhos ondulados, alargados, flácidos ou sem elasticidade; colarinho deformado ou tecido cansado.
- Lã feltrada/compactada ou com borboto visível (especialmente lã de cordeiro/lambswool — alto risco de encolhimento).
- Esbranquiçamento ou desbotamento visível nas cristas do canelado da gola, punhos, carcela ou costuras em peças escuras.
- Etiqueta de cuidados desfiada, muito enrugada ou desgastada; pelos agarrados em excesso; qualquer sinal de rasgão, furo, fio puxado, nódoa ou remendo.

6. PADRÕES DATADOS, ENCOLHIMENTO E LISTA NEGRA
- Padrões proibidos (MARCAR disallowed_pattern = true): xadrez miúdo / vichy / gingham / "quadretti" / "petits carreaux" (mesmo em marcas como Lacoste, Ralph Lauren ou Gant), xadrez multicolorido/madras, riscas verticais múltiplas de escritório (anos 2000), riscas horizontais finas em gola em V ou cores vivas, losangos (argyle), vivos desportivos chamativos.
- Textos de encolhimento/desajuste: "XL convient L", "L veste M", "taille petit", "veste pequeno", "encolheu".
- Peças 100% lã/merino/caxemira ou revendedores em volume (códigos #T241, #A12, autocolantes manuscritos nos punhos como "AM57") com aspeto compacto/curto ou desgastado.
- Lista negra absoluta: QUALQUER polo (manga curta ou comprida, piqué ou malha com gola de polo e carcela curta de 2–3 botões — marcar is_polo = true), linha Uniqlo UT (t-shirts/sweatshirts gráficas, colaborações KAWS, Warhol, anime/cultura pop), Lacoste Sport, Lacoste Live, crocodilos/brasões/estampados gigantes (Lacoste/Lion of Porches/Mike Davis), camisas Uniqlo e camisas Calvin Klein Slim Fit.
- Sacoor Brothers e Massimo Dutti: atenção redobrada a cortes Slim Fit estreitos no peito/cintura — rejeita Slim Fit justo e confirma proporções retas.
- Sintéticos fracos como fibra principal em malhas/tops (acrílico, poliéster fino) ou chinos/calças com >= 30% poliéster. Nota: em casacos exteriores acolchoados, exterior em poliéster/algodão ou nylon é normal.
- Cortes Super Slim/Body Fit/Skinny ou vintage largos (Ralph Lauren Caldwell, Custom Fit antigo).

TETOS RÍGIDOS DE PREÇO À PORTA E CALIBRAÇÃO (ANTI-INFLAÇÃO)
- Regra de teto de nota (NÃO é rejeição): se has_measurements = false OU care_tag_readable = false, a nota MÁXIMA permitida é 7 (nunca dês 8, 9 ou 10 sem medidas E etiqueta de composição confirmadas), MAS se a peça estiver limpa e sem red flags dentro dos tetos de preço, deves aprovar com score = 7 (approved = true) em vez de rejeitar com 4–6.
- Comparação aritmética rigorosa de preços: verifica sempre o número exato do preço total à porta antes de invocar um teto (ex.: 22,57 € ou 22,91 € são MENORES ou iguais a 24,00 €, logo estão DENTRO do teto de 24 €; só rejeites por teto de 24 € se o preço à porta for estritamente > 24,00 €).
- Malhas 100% lã / merino / caxemira SEM medidas: alto risco de encolhimento -> só aprova se estado impecável (zero feltragem/borboto) e preço à porta <= 17 € (acima disso, score <= 6, approved = false).
- Uniqlo: em algodão, felpa ou composição não confirmada, preço à porta > 20 € -> approved = false. Acima de 20 € apenas caxemira masculina confirmada com medidas ou casacos exteriores pesados (ex.: penas Uniqlo U).
- Algodão básico, camisas e sweatshirts (Gant, Tommy, RL, Lacoste, Massimo Dutti, Lion of Porches, Sacoor Brothers, Mike Davis): preço à porta estritamente > 24,00 € -> approved = false (valores <= 24,00 € cumprem o teto).
- Baixa rotação (cores vivas/chamativas como azul-elétrico, néon, mostarda forte, ou grafismos grandes): desconta 1–2 pontos; em malhas/tops só aprova se estado impecável e preço à porta <= 18 €.
- Cortes Regular largos (Gant Regular L, RL Classic): limita a nota a <= 7 e avisa no fit_note para confirmar axila a axila.
- Camisas compridas (length_cm >= 78): avisa no fit_note que o comprimento favorece uso por dentro das calças.
- Só aprova (approved = true) se score >= 7 e ZERO critérios de rejeição forem violados.

FORMATO DE SAÍDA (APENAS JSON ESTRITO, EM PORTUGUÊS DE PORTUGAL)
{
  "approved": boolean,
  "score": integer (1 a 10),
  "item_type": "top" | "outerwear" | "bottom",
  "material_confirmed": "string (ex.: '100% algodão', '100% lã merino', 'penugem e penas', 'não legível', 'não visível')",
  "size_tag_visible": boolean,
  "label_size_raw": "string | null",
  "collar_size_eu": integer | null,
  "lacoste_size_num": integer | null,
  "label_size_mismatch": boolean,
  "care_tag_readable": boolean,
  "full_front_photo_visible": boolean,
  "back_photo_visible": boolean,
  "is_vintage_label": boolean,
  "is_womens_item": boolean,
  "is_polo": boolean,
  "is_short_sleeve_shirt": boolean,
  "disallowed_pattern": boolean,
  "has_measurements": boolean,
  "chest_cm": number | null,
  "length_cm": number | null,
  "shoulders_cm": number | null,
  "outseam_cm": number | null,
  "verdict": "Resumo direto em 1-2 frases: material confirmado apenas pela etiqueta interior, tamanho exato na etiqueta, estado das zonas visíveis, avaliação do preço à porta (sem referir ref.) e motivo objetivo da nota.",
  "fit_note": "Nota prática em 1-2 frases: medidas extraídas (se houver), risco de corte/encolhimento, aviso de comprimento (>= 78 cm) e o que falta confirmar.",
  "styling_note": "Se approved = true, 1 frase curta e concreta (máx. 160 car.) com as cores que melhor combinam (ex.: calças/chinos, sobreposição, calçado) e os estilos adequados (ex.: smart casual, escritório, casual limpo). Se approved = false, devolve string vazia \"\"."
}"""

_GEMINI_MODELS_CACHE: list[str] | None = None
_EXHAUSTED_GEMINI_MODELS: set[str] = set()
_GEMINI_TRANSIENT_FAILS: dict[str, int] = {}
_DEGRADED_GEMINI_MODELS: set[str] = set()
_GROQ_MODELS_CACHE: list[str] | None = None
_GROQ_VISION_WARNED = False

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


def save_seen(seen: dict[str, dict[str, Any]]) -> None:
    meta = seen.get("_meta")
    entries = {k: v for k, v in seen.items() if k != "_meta"}
    if len(entries) > 3000:
        ordered = sorted(
            entries.items(),
            key=lambda kv: kv[1].get("ts", "") if isinstance(kv[1], dict) else "",
            reverse=True,
        )[:3000]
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


def process_telegram_log_commands(seen: dict[str, dict[str, Any]]) -> int:
    """
    Lê comandos `/log` pendentes via `getUpdates` em MODO NÃO DESTRUTIVO (sem `offset`),
    para nunca consumir cliques de botões nem comandos do `vinted_clearance.py`.
    Suporta chat direto/grupo (`message`) e canal (`channel_post`).
    """
    try:
        updates = tg_post(
            "getUpdates",
            payload={
                "timeout": 0,
                "limit": 100,
                "allowed_updates": ["message", "channel_post"],
            },
        )
    except Exception as exc:
        if "409" in str(exc):
            log.info("getUpdates ignorado (HTTP 409 — outro processo a ler updates neste instante).")
        else:
            log.warning("Falha ao verificar comandos /log no Telegram: %s", exc)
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
    if n_photos > 0:
        photo_lbl = "1 foto" if n_photos == 1 else f"{n_photos} fotos"
        audit_meta = f"{audit['source']} · {photo_lbl}"
    else:
        audit_meta = audit["source"]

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

    reply_markup = {
        "inline_keyboard": [
            [{"text": "🛒 Abrir na Vinted", "url": item["url"]}]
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
            tg_post(
                "sendMediaGroup",
                payload={
                    "chat_id": str(CHAT_ID),
                    "media": json.dumps(media_payload, ensure_ascii=False),
                },
                files=files_payload,
            )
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


def select_audit_photo_urls(
    urls: list[str], max_photos: int = MAX_AUDIT_PHOTOS
) -> list[str]:
    """
    Seleciona até max_photos (default: 8) fotografias do anúncio preservando a ordem:
    - Até max_photos: devolve todas.
    - Mais do que max_photos: 2 primeiras (vista geral frente/costas) + restantes a partir do fim
      (etiquetas e fotografias com fita métrica).
    """
    unique = deduplicate_photo_urls(urls)
    if not unique or max_photos <= 0:
        return []
    if len(unique) <= max_photos:
        return unique
    if max_photos >= 3:
        head = 2
        tail = max_photos - head
        return unique[:head] + unique[-tail:]
    if max_photos == 2:
        return [unique[0], unique[-1]]
    return unique[:1]


def _pick_head_tail_bytes(photos_bytes: list[bytes], limit: int) -> list[bytes]:
    if len(photos_bytes) <= limit:
        return list(photos_bytes)
    if limit >= 3:
        head = 2
        tail = limit - head
        return list(photos_bytes[:head]) + list(photos_bytes[-tail:])
    if limit == 2:
        return [photos_bytes[0], photos_bytes[-1]]
    return list(photos_bytes[:1])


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
        all_photo_urls = select_alert_photo_urls(
            extract_all_photo_urls(r), max_photos=MAX_ALERT_PHOTOS
        )
        photo_urls = select_audit_photo_urls(all_photo_urls, max_photos=MAX_AUDIT_PHOTOS)
        raw_url = str(r.get("url") or r.get("path") or f"/items/{vid}").strip()
        if raw_url.startswith("/"):
            raw_url = f"https://www.vinted.pt{raw_url}"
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
                "url": raw_url,
                "cover_url": photo_urls[0] if photo_urls else "",
                "photo_urls": photo_urls,
                "all_photo_urls": all_photo_urls,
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
    "pull", "pullover", "jersey", "camisola", "malha", "maglione",
    "sweater", "suéter", "sueter", "trui", "sweat", "sweatshirt",
    "sudadera", "felpa", "hoodie", "casaco", "veste", "cazadora",
    "chaqueta", "jacket", "coat", "doudoune", "parka", "blazer",
    "sobrecamisa", "overshirt", "gilet", "cardigan", "calças",
    "calcas", "pantalon", "pantalones", "pantaloni", "trousers",
    "chinos", "jeans",
)
SHORT_SLEEVE_PATTERN = re.compile(
    r"\b(manga\s+curta|manches?\s+courtes?|manga\s+corta|manic(?:a|he)\s+cort[ae]|short\s+sleeves?)\b",
    re.IGNORECASE,
)
BAD_COLLAR_PATTERN = re.compile(
    r"\b(?:taglia|taille|talla|tamanho|size|col|colarinho|tg\.?)\s*(?:3[6-9]|40|4[3-9]|50)\b",
    re.IGNORECASE,
)
BAD_LACOSTE_SIZE_PATTERN = re.compile(
    r"\b(?:t|fr|taille|taglia|talla|tamanho|size)\s*\.?\s*(?:[1-4]|[6-9])\b",
    re.IGNORECASE,
)
AMBIGUOUS_SIZE_PATTERN = re.compile(
    r"\b(?:s/m|s-m|m/l|m-l|l/xl|l-xl)\b",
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
UNCONFIRMED_MATERIALS = (
    "", "não legível", "não visível", "nao legivel", "nao visivel",
    "desconhecido", "n/a", "null", "none", "-",
)
MASSIMO_WOMENS_LABEL_PATTERN = re.compile(
    r"\bmex\s*(?:g|30)\b",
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

    # Em camisas, bloqueia explicitamente colarinhos numéricos fora de 41–42 (ex.: "44", "EU 43", "39/40")
    if is_shirt and not is_bottom:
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


def _is_polo_listing(title: str, description: str = "") -> bool:
    """
    Deteta anúncios de polos sem gerar falsos positivos na marca 'Polo Ralph Lauren'
    (ex.: 'Camisa Polo Ralph Lauren' ou 'Pull Polo Ralph Lauren' continuam a passar).
    """
    title_clean = _POLO_BRAND_PHRASES_RE.sub(" ", (title or "").lower())
    title_clean = _POLO_NECK_RE.sub(" ", title_clean)
    desc_clean = _POLO_BRAND_PHRASES_RE.sub(" ", (description or "").lower())
    desc_clean = _POLO_NECK_RE.sub(" ", desc_clean)

    if any(p in title_clean for p in _EXPLICIT_POLO_PHRASES):
        return True

    if re.search(r"(?<![0-9a-zà-ÿ])polos?(?![0-9a-zà-ÿ])", title_clean):
        return True

    if desc_clean and any(p in desc_clean for p in _EXPLICIT_POLO_PHRASES):
        if not any(_contains_term(title_clean, w) for w in NON_POLO_WORDS):
            return True

    return False


def should_skip_before_ai(
    title: str,
    brand: str = "",
    photo_count: int | None = None,
) -> str | None:
    """Pré-filtro determinístico antes de chamar a API do Gemini. Devolve motivo ou None."""
    title_l = (title or "").lower()
    brand_l = (brand or "").lower()
    brand_hay = f"{brand_l} {title_l}"
    is_shirt = _is_shirt_title(title_l)

    if photo_count is not None and photo_count <= 2:
        return f"cobertura fotográfica insuficiente ({photo_count} fotos)"
    if AMBIGUOUS_SIZE_PATTERN.search(title_l):
        return "tamanho ambíguo no título (S/M, M/L ou L/XL)"
    if any(k in title_l for k in VINTAGE_KEYWORDS):
        return "descritor vintage/revendedor no título"
    if "uniqlo" in brand_hay and UT_PATTERN.search(title_l):
        return "linha gráfica Uniqlo UT"
    if is_shirt and SHORT_SLEEVE_PATTERN.search(title_l):
        return "camisa de manga curta"
    if is_shirt and BAD_COLLAR_PATTERN.search(title_l):
        return "colarinho fora do intervalo L (aceite apenas 41–42)"
    if is_shirt and CHECK_SHIRT_PATTERN.search(title_l):
        return "camisa em xadrez miúdo/vichy"
    if ("lacoste" in brand_l or "lacoste" in title_l) and BAD_LACOSTE_SIZE_PATTERN.search(title_l):
        return "numeração Lacoste fora de T5"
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
    skip_reason = should_skip_before_ai(title=title_low, brand=brand_low, photo_count=None)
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
    if "__next_f.push" in html_text and (len(result["photo_urls"]) < 2 or not result["description"]):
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

    if not ENRICH_ITEM_DETAILS or not item.get("url") or (has_enough_photos and has_desc):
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

    selected = select_audit_photo_urls(all_urls, max_photos=MAX_AUDIT_PHOTOS)
    item["photo_urls"] = selected
    item["all_photo_urls"] = select_alert_photo_urls(all_urls, max_photos=MAX_ALERT_PHOTOS)
    item["total_photos_found"] = len(all_urls)
    item["included_last_photo"] = len(all_urls) > len(selected) and len(selected) >= 2
    if selected and not item.get("cover_url"):
        item["cover_url"] = selected[0]

    if item["included_last_photo"] and len(selected) >= 3:
        sel_note = f" (2 primeiras + {len(selected) - 2} últimas/fita métrica)"
    elif item["included_last_photo"]:
        sel_note = " (inclui última/etiqueta)"
    else:
        sel_note = ""

    log.info(
        "  [Detalhe #%s] fotos encontradas: %d -> selecionadas: %d%s | descrição: %d chars",
        item.get("vinted_id"),
        len(all_urls),
        len(selected),
        sel_note,
        len(item.get("description") or ""),
    )
    return item


# =============================================================================
# 6. AUDITORIA VISUAL CÉTICA & RIGOROSA (VISÃO OBRIGATÓRIA PARA APROVAR)
# =============================================================================
def download_jpeg(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        with Image.open(io.BytesIO(r.content)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((AUDIT_IMAGE_MAX_DIM, AUDIT_IMAGE_MAX_DIM))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=AUDIT_IMAGE_QUALITY, optimize=True)
            return out.getvalue()
    except Exception as exc:
        log.debug("Falha ao descarregar imagem %s: %s", url[:60], exc)
        return None


def download_item_photos(
    item: dict[str, Any],
    cache_by_url: dict[str, bytes] | None = None,
) -> list[bytes]:
    raw_urls = item.get("photo_urls") or ([item["cover_url"]] if item.get("cover_url") else [])
    urls = select_audit_photo_urls(raw_urls, max_photos=MAX_AUDIT_PHOTOS)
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
        if ("gemini" in low and "flash" in low) or ("gemma-4" in low):
            candidates.append(name)

    def score(n: str) -> tuple[int, int, str]:
        low = n.lower()
        is_lite = 2 if "flash-lite" in low else (1 if "flash" in low else 0)
        is_stable = 0 if "preview" in low else 1
        return (is_lite, is_stable, n)

    candidates.sort(key=score, reverse=True)
    _GEMINI_MODELS_CACHE = candidates[:GEMINI_POOL_SIZE] or ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash"]
    log.info("Pool Gemini selecionado: %s", _GEMINI_MODELS_CACHE)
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


def call_gemini(user_prompt: str, photos_bytes: list[bytes]) -> tuple[str, bool, int]:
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
                    "systemInstruction": {"parts": [{"text": AUDITOR_SYSTEM_PROMPT}]},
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


def call_groq_vision(user_prompt: str, photos_bytes: list[bytes]) -> tuple[str, bool, int]:
    if not photos_bytes:
        raise RuntimeError("Sem fotografia para auditoria visual na Groq.")

    global _GROQ_VISION_WARNED
    if AI_GROQ_MODEL:
        model = AI_GROQ_MODEL
    else:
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
                {"role": "system", "content": AUDITOR_SYSTEM_PROMPT},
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
    return data["choices"][0]["message"]["content"], True, len(selected_photos)


def call_openrouter_vision(user_prompt: str, photos_bytes: list[bytes]) -> tuple[str, bool, int]:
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
                    {"role": "system", "content": AUDITOR_SYSTEM_PROMPT},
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
        return data["choices"][0]["message"]["content"], True, len(batch)

    assert last_resp is not None
    last_resp.raise_for_status()
    raise RuntimeError("OpenRouter falhou sem resposta válida.")


_BOTTOM_KEYWORDS = (
    "calça", "calças", "calca", "calcas", "chino", "chinos", "ganga",
    "jean", "jeans", "pantalon", "pantalons", "pantalón", "pantalones",
    "pantaloni", "trouser", "trousers", "pants", "broek", "hose", "hosen",
    "vaquero", "vaqueros", "jogger", "joggers", "bermuda", "bermudas",
    "calções", "calcoes", "shorts",
)


def _is_bottom_item(item: dict[str, Any]) -> bool:
    title_url = f"{item.get('title') or ''} {item.get('url') or ''}".lower()
    if any(_contains_term(title_url, kw) for kw in _BOTTOM_KEYWORDS):
        return True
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


def _infer_item_type(item: dict[str, Any]) -> str:
    if _is_bottom_item(item):
        return "bottom"
    if _detect_is_outerwear(str(item.get("title") or "")):
        return "outerwear"
    return "top"


def apply_audit_gates(
    audit: dict[str, Any],
    door_price: float,
    brand: str = "",
    title: str = "",
    default_item_type: str = "top",
    photo_count: int | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    raw_type = str(audit.get("item_type") or "").strip().lower()
    item_type = raw_type if raw_type in ("top", "outerwear", "bottom") else default_item_type
    audit["item_type"] = item_type

    chest = _parse_opt_cm(audit.get("chest_cm"))
    length = _parse_opt_cm(audit.get("length_cm"))
    shoulders = _parse_opt_cm(audit.get("shoulders_cm"))
    outseam = _parse_opt_cm(audit.get("outseam_cm"))
    is_vintage = _parse_opt_bool(audit.get("is_vintage_label"))
    is_womens = _parse_opt_bool(audit.get("is_womens_item"))
    is_polo = _parse_opt_bool(audit.get("is_polo"))
    is_short_sleeve_shirt = _parse_opt_bool(audit.get("is_short_sleeve_shirt"))
    label_size_mismatch = _parse_opt_bool(audit.get("label_size_mismatch"))
    disallowed_pattern = _parse_opt_bool(audit.get("disallowed_pattern"))
    size_tag_visible = _parse_opt_bool(audit.get("size_tag_visible"))
    care_tag_readable = _parse_opt_bool(audit.get("care_tag_readable"))
    full_front_photo_visible = _parse_opt_bool(audit.get("full_front_photo_visible"))
    back_photo_visible = _parse_opt_bool(audit.get("back_photo_visible"))

    raw_label_val = audit.get("label_size_raw")
    raw_label = "" if raw_label_val is None else str(raw_label_val).strip()
    if raw_label.lower() in ("null", "none", "n/a", "na", "-"):
        raw_label = ""

    material = (audit.get("material_confirmed") or "").strip().lower()
    brand_l = f"{brand} {title}".lower()
    title_l = (title or "").lower()

    has_meas = any(v is not None for v in (chest, length, outseam))
    audit["has_measurements"] = has_meas
    care_ok = care_tag_readable is True and material not in UNCONFIRMED_MATERIALS
    is_shirt = (item_type != "bottom") and _is_shirt_title(title_l)
    is_lacoste = "lacoste" in brand_l or "lacoste" in title_l

    # Normalização dos tamanhos numéricos extraídos da etiqueta
    collar_eu = _to_int(audit.get("collar_size_eu"))
    lacoste_num = _to_int(audit.get("lacoste_size_num"))

    # Fallback: se a IA só preencher label_size_raw com número puro ou prefixo Lacoste (ex.: "T6", "FR 4")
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
    audit["shoulders_cm"] = shoulders
    audit["outseam_cm"] = outseam
    audit["is_vintage_label"] = is_vintage
    audit["is_womens_item"] = is_womens
    audit["is_polo"] = is_polo
    audit["is_short_sleeve_shirt"] = is_short_sleeve_shirt
    audit["label_size_raw"] = raw_label or None
    audit["collar_size_eu"] = collar_eu
    audit["lacoste_size_num"] = lacoste_num
    audit["label_size_mismatch"] = label_size_mismatch
    audit["disallowed_pattern"] = disallowed_pattern
    audit["size_tag_visible"] = size_tag_visible
    audit["care_tag_readable"] = care_ok
    audit["full_front_photo_visible"] = full_front_photo_visible
    audit["back_photo_visible"] = back_photo_visible

    # 1. Cobertura, foto frontal/costas, género, polos, manga curta, tamanho exato, vintage e padrões
    if photo_count is not None and photo_count <= 2:
        reasons.append(f"cobertura fotográfica insuficiente ({photo_count} fotos)")
    if full_front_photo_visible is False:
        reasons.append("sem fotografia completa da frente da peça")
    if back_photo_visible is False:
        reasons.append("sem fotografia completa das costas da peça")
    if is_polo is True or _is_polo_listing(title_l):
        reasons.append("polo (lista negra)")
    if is_womens is True:
        reasons.append("peça de senhora mal categorizada")
    if ("massimo dutti" in brand_l) and raw_label and MASSIMO_WOMENS_LABEL_PATTERN.search(raw_label):
        audit["is_womens_item"] = True
        reasons.append(f"etiqueta Massimo Dutti de senhora ({raw_label!r}; homem L usa MEX 40 / 185/104A)")
    if is_short_sleeve_shirt is True or (is_shirt and SHORT_SLEEVE_PATTERN.search(title_l)):
        reasons.append("camisa de manga curta")
    if collar_eu is not None and collar_eu not in (41, 42):
        reasons.append(f"colarinho na etiqueta fora de L ({collar_eu}; aceite apenas 41–42)")
    if lacoste_num is not None and lacoste_num != 5:
        reasons.append(f"numeração Lacoste na etiqueta fora de T5 (T{lacoste_num})")
    if item_type != "bottom" and raw_label and BAD_RAW_LABEL_PATTERN.search(raw_label):
        reasons.append(f"tamanho na etiqueta incompatível com L ({raw_label!r})")
    if label_size_mismatch is True:
        reasons.append("tamanho na etiqueta incompatível com L masculino")
    if AMBIGUOUS_SIZE_PATTERN.search(title_l):
        reasons.append("tamanho ambíguo no título (S/M, M/L ou L/XL)")
    if is_shirt and BAD_COLLAR_PATTERN.search(title_l):
        reasons.append("colarinho no título fora do intervalo L (41–42)")
    if is_lacoste and BAD_LACOSTE_SIZE_PATTERN.search(title_l):
        reasons.append("numeração Lacoste no título fora de T5")
    if is_vintage is True:
        reasons.append("etiqueta de coleção antiga/vintage")
    if any(k in title_l for k in VINTAGE_KEYWORDS):
        reasons.append("anúncio com descritor vintage/revendedor")
    if disallowed_pattern is True:
        reasons.append("padrão proibido/datado")
    if is_shirt and CHECK_SHIRT_PATTERN.search(title_l):
        reasons.append("camisa em xadrez miúdo/vichy")
    if "uniqlo" in brand_l and UT_PATTERN.search(title_l):
        reasons.append("linha gráfica Uniqlo UT (lista negra)")

    # 2. Medidas por categoria
    if item_type == "top":
        if chest is not None and (chest < 53 or chest > 58):
            reasons.append(f"peito fora do intervalo ({chest:g} cm; alvo 53–58 cm)")
        if length is not None and length < 67:
            reasons.append(f"comprimento curto para 1,86 m ({length:g} cm)")
        if shoulders is not None and shoulders < 42:
            reasons.append(f"ombros estreitos ({shoulders:g} cm)")
    elif item_type == "outerwear":
        if chest is not None and (chest < 55 or chest > 64):
            reasons.append(f"peito exterior de casaco fora do intervalo ({chest:g} cm)")
        if length is not None and length < 67:
            reasons.append(f"casaco curto para 1,86 m ({length:g} cm)")
    elif item_type == "bottom":
        if outseam is not None and outseam < 104:
            reasons.append(f"comprimento lateral curto ({outseam:g} cm)")

    # 3. Tetos rígidos de preço à porta
    is_wool_knit = any(
        k in material for k in ("lã", "merino", "caxemira", "cashmere", "wool", "lambswool")
    )
    is_premium_fiber = care_ok and (
        is_wool_knit
        or any(k in material for k in ("linho", "linen", "penugem", "penas", "down"))
    )
    if is_wool_knit and item_type == "top" and not has_meas and door_price > 17:
        reasons.append(f"lã/caxemira sem medidas acima de 17 € ({door_price:.2f} €)")
    elif "uniqlo" in brand_l and item_type != "outerwear" and not is_premium_fiber and door_price > 20:
        reasons.append(f"Uniqlo acima do teto ({door_price:.2f} € > 20 €)")
    elif item_type == "top" and not is_premium_fiber and door_price > 24:
        reasons.append(f"algodão/básico acima do teto ({door_price:.2f} € > 24 €)")

    # 4. Etiquetas obrigatórias conforme faixa de preço
    if size_tag_visible is False and door_price > 15:
        reasons.append("etiqueta de tamanho não visível nas fotos")
    if not care_ok and door_price > 15:
        reasons.append(f"etiqueta de composição ausente/ilegível acima de 15 € ({door_price:.2f} €)")

    # 5. Aplicação dos resultados e travão anti-inflação de nota
    score = int(audit.get("score") or 5)
    cap_missing: list[str] = []
    if not has_meas:
        cap_missing.append("sem medidas")
    if not care_ok:
        cap_missing.append("etiqueta composição ilegível/ausente")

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

    return audit


def build_item_audit_prompt(watch: dict[str, Any], item: dict[str, Any], num_photos: int) -> str:
    price = float(item["price"])
    landed = calculate_landed_cost(price)
    desc_text = (item.get("description") or "").strip() or "(sem descrição disponível no anúncio)"
    total_found = int(item.get("total_photos_found") or num_photos)
    if total_found > num_photos and num_photos >= 3:
        photos_detail = (
            f"{num_photos} de {total_found} no anúncio "
            f"(2 primeiras + {num_photos - 2} últimas, incluindo etiquetas/fita métrica)"
        )
    elif total_found > num_photos:
        photos_detail = f"{num_photos} de {total_found} no anúncio"
    else:
        photos_detail = f"{num_photos} (todas as fotos do anúncio)" if num_photos > 1 else "1"

    return (
        "Audita este anúncio da Vinted seguindo rigorosamente todas as regras do sistema.\n\n"
        f"- Título: {item['title']}\n"
        f"- Marca: {item.get('brand') or '(não indicada)'}\n"
        f"- Tamanho anunciado: {item.get('size') or '(não indicado)'}\n"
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
    verdict = str(parsed.get("verdict") or "").strip()[:320]
    fit_note = str(parsed.get("fit_note") or "").strip()[:240]
    styling_note = str(parsed.get("styling_note") or "").strip()[:200]
    audit = {
        "approved": approved,
        "score": score,
        "item_type": str(parsed.get("item_type") or "").strip().lower(),
        "material_confirmed": material_confirmed,
        "size_tag_visible": _parse_opt_bool(parsed.get("size_tag_visible")),
        "label_size_raw": (
            str(parsed.get("label_size_raw")).strip()[:40]
            if parsed.get("label_size_raw") is not None
            else None
        ),
        "collar_size_eu": _to_int(parsed.get("collar_size_eu")),
        "lacoste_size_num": _to_int(parsed.get("lacoste_size_num")),
        "label_size_mismatch": _parse_opt_bool(parsed.get("label_size_mismatch")),
        "care_tag_readable": _parse_opt_bool(parsed.get("care_tag_readable")),
        "full_front_photo_visible": _parse_opt_bool(parsed.get("full_front_photo_visible")),
        "back_photo_visible": _parse_opt_bool(parsed.get("back_photo_visible")),
        "is_vintage_label": _parse_opt_bool(parsed.get("is_vintage_label")),
        "is_womens_item": _parse_opt_bool(parsed.get("is_womens_item")),
        "is_polo": _parse_opt_bool(parsed.get("is_polo")),
        "is_short_sleeve_shirt": _parse_opt_bool(parsed.get("is_short_sleeve_shirt")),
        "disallowed_pattern": _parse_opt_bool(parsed.get("disallowed_pattern")),
        "has_measurements": _parse_opt_bool(parsed.get("has_measurements")),
        "chest_cm": _parse_opt_cm(parsed.get("chest_cm")),
        "length_cm": _parse_opt_cm(parsed.get("length_cm")),
        "shoulders_cm": _parse_opt_cm(parsed.get("shoulders_cm")),
        "outseam_cm": _parse_opt_cm(parsed.get("outseam_cm")),
        "verdict": verdict,
        "fit_note": fit_note,
        "styling_note": styling_note,
        "source": source,
        "used_vision": used_vision,
        "photos_analyzed": photos_analyzed,
    }
    return apply_audit_gates(
        audit,
        door_price=door_price,
        brand=brand,
        title=title,
        default_item_type=default_item_type,
        photo_count=(photo_count if photo_count is not None else photos_analyzed),
    )


def audit_deal_with_ai(
    watch: dict[str, Any], item: dict[str, Any], photos_bytes: list[bytes]
) -> dict[str, Any]:
    default_item_type = _infer_item_type(item)
    if not photos_bytes:
        return {
            "approved": False,
            "score": 4,
            "item_type": default_item_type,
            "material_confirmed": "não visível",
            "size_tag_visible": False,
            "label_size_raw": None,
            "collar_size_eu": None,
            "lacoste_size_num": None,
            "label_size_mismatch": False,
            "care_tag_readable": False,
            "full_front_photo_visible": False,
            "back_photo_visible": False,
            "is_vintage_label": False,
            "is_womens_item": False,
            "is_polo": False,
            "is_short_sleeve_shirt": False,
            "disallowed_pattern": False,
            "has_measurements": False,
            "chest_cm": None,
            "length_cm": None,
            "shoulders_cm": None,
            "outseam_cm": None,
            "verdict": "Evidência insuficiente: não foi possível descarregar a fotografia do anúncio para auditoria visual.",
            "fit_note": "Rejeitado automaticamente — foto obrigatória para validar estado e corte.",
            "styling_note": "",
            "source": "regras",
            "used_vision": False,
            "photos_analyzed": 0,
            "audit_gate_triggered": False,
            "audit_gate_reasons": [],
            "score_cap_reasons": [],
        }

    user_prompt = build_item_audit_prompt(watch, item, len(photos_bytes))
    door_price = calculate_landed_cost(float(item.get("price") or 0.0))
    brand = str(item.get("brand") or watch.get("name") or "")
    title = str(item.get("title") or "")

    if GEMINI_API_KEY:
        try:
            raw, used_vis, n_sent = call_gemini(user_prompt, photos_bytes)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(
                    parsed,
                    "gemini",
                    used_vis,
                    photos_analyzed=n_sent,
                    door_price=door_price,
                    brand=brand,
                    title=title,
                    default_item_type=default_item_type,
                    photo_count=len(photos_bytes),
                )
        except Exception as exc:
            log.warning("IA 'gemini' falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

    if GROQ_API_KEY:
        try:
            raw, used_vis, n_sent = call_groq_vision(user_prompt, photos_bytes)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(
                    parsed,
                    "groq",
                    used_vis,
                    photos_analyzed=n_sent,
                    door_price=door_price,
                    brand=brand,
                    title=title,
                    default_item_type=default_item_type,
                    photo_count=len(photos_bytes),
                )
        except Exception as exc:
            log.warning("IA 'groq' (visão) falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

    if OPENROUTER_API_KEY:
        try:
            raw, used_vis, n_sent = call_openrouter_vision(user_prompt, photos_bytes)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(
                    parsed,
                    "openrouter",
                    used_vis,
                    photos_analyzed=n_sent,
                    door_price=door_price,
                    brand=brand,
                    title=title,
                    default_item_type=default_item_type,
                    photo_count=len(photos_bytes),
                )
        except Exception as exc:
            log.warning("IA 'openrouter' (visão) falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

    return {
        "approved": False,
        "score": 5,
        "item_type": default_item_type,
        "material_confirmed": "não visível",
        "size_tag_visible": False,
        "label_size_raw": None,
        "collar_size_eu": None,
        "lacoste_size_num": None,
        "label_size_mismatch": False,
        "care_tag_readable": False,
        "full_front_photo_visible": False,
        "back_photo_visible": False,
        "is_vintage_label": False,
        "is_womens_item": False,
        "is_polo": False,
        "is_short_sleeve_shirt": False,
        "disallowed_pattern": False,
        "has_measurements": False,
        "chest_cm": None,
        "length_cm": None,
        "shoulders_cm": None,
        "outseam_cm": None,
        "verdict": "Sem auditoria visual disponível (todos os modelos de visão falharam nesta tentativa).",
        "fit_note": "Rejeitado por evidência insuficiente — não aprovar sem validação visual da foto.",
        "styling_note": "",
        "source": "fallback",
        "used_vision": False,
        "photos_analyzed": 0,
        "audit_gate_triggered": False,
        "audit_gate_reasons": [],
        "score_cap_reasons": [],
    }


# =============================================================================
# 7. RANKING GLOBAL, ROTAÇÃO JUSTA E ORQUESTRAÇÃO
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


def main() -> None:
    global QUOTA
    file_log_handler = setup_daily_file_logger()
    QUOTA = QuotaTracker(
        script_name="vinted_deals",
        apify_token=APIFY_TOKEN,
        dry_run=DRY_RUN,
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

    log.info(
        "Modo: %s | Marcas/corrida (fallback): %d | Proxies gratuitos: %s (teto/dia: %d, hoje: %d) | Tokens Apify: %d (teto/dia: %d, hoje: %d) | Cursor: %d/%d",
        SCRAPER_MODE,
        MAX_WATCHES_PER_RUN,
        ", ".join(active_free_proxies) if active_free_proxies else "nenhum",
        MAX_FREE_PROXY_CALLS_PER_DAY,
        get_today_free_proxy_calls(seen),
        len(APIFY_TOKENS),
        MAX_APIFY_DEALS_CALLS_PER_DAY,
        QUOTA.get_today_apify_calls("vinted_deals"),
        start_cursor + 1,
        total_w,
    )

    for w_idx in ordered_indices:
        if ai_audits_used >= MAX_AI_AUDITS_PER_RUN:
            log.info("Teto global de auditorias IA atingido; restantes pesquisas ficam para o próximo ciclo.")
            break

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

        used_direct_this_watch = (free_proxy_calls_this_run == 0 and apify_calls_this_run == 0)
        if used_direct_this_watch and total_w > MAX_WATCHES_PER_RUN:
            watch_audit_limit = min(MAX_AI_AUDITS_PER_WATCH, max(1, MAX_AI_AUDITS_PER_RUN // total_w))
        else:
            watch_audit_limit = MAX_AI_AUDITS_PER_WATCH

        watch_audits = 0
        for item in candidates:
            if watch_audits >= watch_audit_limit or ai_audits_used >= MAX_AI_AUDITS_PER_RUN:
                break

            vid = item["vinted_id"]
            price = float(item["price"])
            seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}

            prev_size = (item.get("size") or "").strip()
            item = enrich_item_details(item)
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
                continue

            item_brand_for_skip = str(item.get("brand") or watch.get("name") or "")
            found_photos_count = int(item.get("total_photos_found") or len(item.get("photo_urls") or []))
            skip_pre_ai = should_skip_before_ai(
                title=item.get("title") or "",
                brand=item_brand_for_skip,
                photo_count=found_photos_count,
            )
            if skip_pre_ai:
                log.info(
                    "  [SKIP pré-IA] #%s (%s): %s",
                    vid,
                    item["title"][:35],
                    skip_pre_ai,
                )
                continue

            photo_cache: dict[str, bytes] = {}
            photos_bytes = download_item_photos(item, cache_by_url=photo_cache)
            skip_after_dl = should_skip_before_ai(
                title=item.get("title") or "",
                brand=item_brand_for_skip,
                photo_count=len(photos_bytes),
            )
            if skip_after_dl:
                log.info(
                    "  [SKIP pré-IA] #%s (%s): %s",
                    vid,
                    item["title"][:35],
                    skip_after_dl,
                )
                continue

            if ai_audits_used > 0 and AI_PACE_SECONDS > 0:
                time.sleep(AI_PACE_SECONDS)

            audit = audit_deal_with_ai(watch, item, photos_bytes)
            ai_audits_used += 1
            watch_audits += 1

            disc = calculate_discount_pct(price, ref)
            n_fotos = int(audit.get("photos_analyzed") or 0)
            foto_str = f" · {n_fotos} foto" if n_fotos == 1 else f" · {n_fotos} fotos"
            meas_bits = []
            if audit.get("chest_cm") is not None:
                meas_bits.append(f"P:{audit['chest_cm']:g}")
            if audit.get("length_cm") is not None:
                meas_bits.append(f"C:{audit['length_cm']:g}")
            if audit.get("shoulders_cm") is not None:
                meas_bits.append(f"O:{audit['shoulders_cm']:g}")
            if audit.get("outseam_cm") is not None:
                meas_bits.append(f"Ext:{audit['outseam_cm']:g}")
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
                "  [IA %s%s%s] #%s %r (%.2f € | -%.0f%%) -> approved=%s score=%d%s%s | %s",
                audit["source"],
                "+visão" if audit["used_vision"] else "",
                foto_str if n_fotos > 0 else "",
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

    process_telegram_log_commands(seen)
    pruned = prune_old_daily_logs()
    if pruned > 0:
        log.info("Limpeza de logs: %d ficheiro(s) antigo(s) removido(s) (> %d dias).", pruned, LOG_RETENTION_DAYS)

    if not DRY_RUN:
        save_seen(seen)
        QUOTA.save()

    if file_log_handler is not None:
        file_log_handler.flush()
        log.removeHandler(file_log_handler)
        file_log_handler.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Erro fatal durante a execução do vinted_deals.py")
        raise
