import json
import logging
import os
import re
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("dezcontos")

CHANNEL_URL = "https://t.me/s/bilbiamtengarsada"
SEEN_PATH = Path("seen.json")
FILTERS_PATH = Path("filters.json")
MAX_SEEN_IDS = 1000

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TEST_NTFY = os.environ.get("TEST_NTFY", "false").lower() == "true"

ASIN_RE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)", re.IGNORECASE)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    state["seen_ids"] = state["seen_ids"][-MAX_SEEN_IDS:]
    SEEN_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def send_ntfy(
    http: httpx.Client,
    title: str,
    message: str,
    deal_url: str = "",
    tg_url: str = "",
    priority: int = 4,
) -> None:
    payload: dict = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": ["fire"],
    }
    actions = []
    if deal_url:
        payload["click"] = deal_url
        actions.append({"action": "view", "label": "Abrir oferta", "url": deal_url})
    if tg_url:
        actions.append({"action": "view", "label": "Ver post", "url": tg_url})
    if actions:
        payload["actions"] = actions

    resp = http.post(NTFY_SERVER, json=payload, timeout=15)
    resp.raise_for_status()


def fetch_posts(http: httpx.Client) -> list[dict]:
    resp = http.get(CHANNEL_URL, timeout=20)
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

        links = [a["href"] for a in msg.select("div.tgme_widget_message_text a[href]")]
        deal_url = next(
            (u for u in links if "dezcontos.pt" not in u.lower() and "t.me/" not in u.lower()),
            links[0] if links else "",
        )

        image_url = None
        photo_el = msg.select_one("a.tgme_widget_message_photo_wrap")
        if photo_el and "style" in photo_el.attrs:
            match = re.search(r"url\(['\"]?([^'\")]+)['\"]?\)", photo_el["style"])
            if match:
                image_url = match.group(1)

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


def passes_local_filter(text: str, cfg: dict) -> bool:
    t = text.lower()
    if any(kw.lower() in t for kw in cfg.get("exclude_keywords", [])):
        return False
    includes = cfg.get("include_keywords", [])
    if includes and not any(kw.lower() in t for kw in includes):
        return False
    return True


def resolve_final_url(http: httpx.Client, url: str) -> tuple[str, str | None]:
    if not url:
        return "", None
    final_url = url
    try:
        with http.stream("GET", url, timeout=10) as resp:
            final_url = str(resp.url)
    except Exception as exc:
        log.warning("Falha ao resolver URL %s: %s", url, exc)

    asin_match = ASIN_RE.search(final_url)
    asin = asin_match.group(1).upper() if asin_match else None
    return final_url, asin


def evaluate_deal(
    client: genai.Client,
    http: httpx.Client,
    post: dict,
    final_url: str,
    asin: str | None,
    cfg: dict,
) -> dict:
    min_disc = cfg.get("min_real_discount_pct", 30)
    max_price = cfg.get("max_price_eur", 1000)

    prompt = f"""Analisa esta promoção publicada no canal português Dezcontos.pt (Amazon.es ou lojas PT).

Texto da publicação:
{post['text']}

URL final: {final_url}
ASIN Amazon: {asin or 'N/A'}

Regras rigorosas:
1. Identifica o modelo exato, o preço promocional (lê da imagem se não estiver no texto) e eventuais condições (cupão, subscrição, compra múltipla).
2. Pesquisa o preço habitual real deste modelo exato na Amazon.es e em Portugal (KuantoKusta, Worten, PcComponentes). Ignora preços riscados/PVPR inflacionados.
3. Calcula o desconto real aproximado face ao preço normal de mercado.
4. Define "imperdivel": true APENAS se:
   - O preço promocional for <= {max_price} EUR; E
   - O desconto real for >= {min_disc}% OU for um mínimo histórico verificável num produto de marca reconhecida / mérito técnico claro (descarta marcas genéricas com preço artificial).

Responde APENAS com JSON válido (sem markdown nem texto fora do JSON):
{{
  "imperdivel": false,
  "produto": "Nome curto do modelo",
  "preco_promo_eur": 0.0,
  "preco_mercado_habitual_eur": 0.0,
  "desconto_real_pct": 0,
  "condicoes": "Nenhuma",
  "justificacao": "1 a 2 frases objetivas."
}}"""

    contents: list = [prompt]
    if post["image_url"]:
        try:
            img_resp = http.get(post["image_url"], timeout=10)
            if img_resp.status_code == 200:
                contents.append(
                    types.Part.from_bytes(data=img_resp.content, mime_type="image/jpeg")
                )
        except Exception as exc:
            log.warning("Falha ao descarregar imagem: %s", exc)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=contents,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.1,
        ),
    )

    raw = (response.text or "").strip()
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        log.warning("Resposta sem JSON válido: %s", raw[:200])
        return {"imperdivel": False}

    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        log.warning("JSON inválido: %s", match.group(0)[:200])
        return {"imperdivel": False}


def main() -> None:
    with httpx.Client(follow_redirects=True, headers=HEADERS) as http:
        if TEST_NTFY:
            send_ntfy(
                http,
                title="Teste Dezcontos Monitor",
                message="Ligação GitHub Actions -> ntfy funcional.",
                deal_url="https://www.dezcontos.pt/",
                priority=3,
            )
            log.info("Notificação de teste enviada.")
            return

        cfg = load_json(FILTERS_PATH, {})
        state = load_json(
            SEEN_PATH,
            {"initialized": False, "seen_ids": [], "alerted_asins": {}},
        )
        seen_set = set(state.get("seen_ids", []))
        alerted_asins: dict = state.get("alerted_asins", {})
        cooldown_s = cfg.get("asin_cooldown_hours", 24) * 3600

        # Limpa ASINs cujo cooldown já expirou
        now = time.time()
        alerted_asins = {k: v for k, v in alerted_asins.items() if (now - v) < cooldown_s}
        state["alerted_asins"] = alerted_asins

        posts = fetch_posts(http)
        log.info("Encontradas %d publicações na pré-visualização.", len(posts))

        if not state.get("initialized"):
            state["seen_ids"] = [p["id"] for p in posts]
            state["initialized"] = True
            save_state(state)
            log.info("Estado inicializado com %d posts existentes.", len(posts))
            return

        new_posts = [p for p in posts if p["id"] not in seen_set]
        if not new_posts:
            log.info("Sem novas publicações.")
            save_state(state)
            return

        client = genai.Client(api_key=GEMINI_API_KEY)

        for post in new_posts:
            state["seen_ids"].append(post["id"])
            seen_set.add(post["id"])

            if not passes_local_filter(post["text"], cfg):
                log.info("Ignorado (filtro local): %s", post["id"])
                continue

            final_url, asin = resolve_final_url(http, post["url"])
            if asin and asin in alerted_asins:
                log.info("Ignorado (cooldown ASIN %s): %s", asin, post["id"])
                continue

            log.info("A avaliar %s (ASIN=%s)...", post["id"], asin or "-")
            verdict = evaluate_deal(client, http, post, final_url, asin, cfg)

            if verdict.get("imperdivel"):
                produto = verdict.get("produto", "Oferta")
                p_promo = verdict.get("preco_promo_eur", "?")
                p_mkt = verdict.get("preco_mercado_habitual_eur", "?")
                disc = verdict.get("desconto_real_pct", "?")
                cond = verdict.get("condicoes", "Nenhuma")
                just = verdict.get("justificacao", "")

                body = (
                    f"Promo: {p_promo} EUR | Habitual: {p_mkt} EUR (-{disc}% real)\n"
                    f"Condições: {cond}\n\n"
                    f"{just}"
                )
                send_ntfy(
                    http,
                    title=f"Imperdível: {produto}",
                    message=body,
                    deal_url=final_url or post["url"],
                    tg_url=post["tg_url"],
                )
                if asin:
                    state["alerted_asins"][asin] = time.time()
                log.info("ALERTA ENVIADO: %s", produto)
            else:
                log.info(
                    "Rejeitado: %s — %s",
                    verdict.get("produto", "?"),
                    verdict.get("justificacao", ""),
                )

        save_state(state)


if __name__ == "__main__":
    main()
      
