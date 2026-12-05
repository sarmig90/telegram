import json
import logging
import os
import re
import time
from pathlib import Path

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


class RateLimitReached(Exception):
    pass


class FatalAPIError(Exception):
    pass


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


def to_float(val, default: float = 0.0) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = re.sub(r"[^\d.,-]", "", val).replace(",", ".")
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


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


def normalize_text(s: str) -> str:
    return s.lower().replace("\ufe0f", "")


def passes_local_filter(text: str, cfg: dict) -> bool:
    t = normalize_text(text)
    excludes = [kw for kw in cfg.get("exclude_keywords", []) if kw]
    if excludes and any(normalize_text(kw) in t for kw in excludes):
        return False
    includes = [kw for kw in cfg.get("include_keywords", []) if kw]
    if includes and not any(normalize_text(kw) in t for kw in includes):
        return False
    return True


def resolve_final_url(http: httpx.Client, url: str) -> tuple[str, str | None]:
    if not url:
        return "", None
    final_url = url
    try:
        with http.stream("GET", url, timeout=10) as resp:
            chain = [str(r.url) for r in resp.history] + [str(resp.url)]
            es_url = next((u for u in chain if "amazon.es/" in u.lower()), None)
            final_url = es_url or str(resp.url)
    except Exception as exc:
        log.warning("Falha ao resolver URL %s: %s", url, exc)

    asin_match = ASIN_RE.search(final_url)
    asin = asin_match.group(1).upper() if asin_match else None
    if asin and "amazon.es" in final_url.lower():
        final_url = f"https://www.amazon.es/dp/{asin}"
    return final_url, asin


def evaluate_deal(
    client: genai.Client,
    http: httpx.Client,
    post: dict,
    final_url: str,
    asin: str | None,
    cfg: dict,
) -> dict:
    model_name = cfg.get("model", "gemini-3.5-flash-lite")
    min_disc = cfg.get("min_real_discount_pct", 30)
    min_savings = cfg.get("min_savings_eur", 15)
    max_price = cfg.get("max_price_eur", 1500)

    search_stats = {"calls": 0, "results": 0}

    def pesquisar_web(query: str, region: str) -> str:
        """Pesquisa preços e histórico de mercado na web.

        Args:
            query: Termos de pesquisa (ex.: marca modelo preço KuantoKusta ou ASIN idealo.es).
            region: Código de região: 'pt-pt' para Portugal, 'es-es' para Espanha ou 'wt-wt' global.
        """
        reg = region if region in ("pt-pt", "es-es", "wt-wt") else "pt-pt"
        search_stats["calls"] += 1
        time.sleep(1.5)
        try:
            results = DDGS(timeout=10).text(
                query,
                region=reg,
                max_results=6,
                backend="auto",
            )
        except Exception as exc:
            log.warning("Erro na pesquisa web (%s): %s", query, exc)
            return "Erro temporário na pesquisa web."

        if not results:
            log.info("Pesquisa web [%s] '%s' -> 0 resultados", reg, query)
            return "Sem resultados encontrados para esta pesquisa."

        search_stats["results"] += len(results)
        log.info("Pesquisa web [%s] '%s' -> %d resultados", reg, query, len(results))
        lines = []
        for r in results[:6]:
            title = r.get("title", "")
            href = r.get("href", "")
            body = r.get("body", "")
            lines.append(f"- {title}\n  URL: {href}\n  Resumo: {body}")
        return "\n".join(lines)[:4000]

    prompt = f"""Atua como analista de preços rigoroso e cético para o mercado português (Amazon.es e retalho em Portugal).

Publicação do canal Dezcontos.pt:
{post['text']}

URL resolvido: {final_url}
ASIN Amazon.es: {asin or 'N/A'}

Protocolo obrigatório de auditoria:
1. Produto e preço promocional real:
   - Identifica marca, referência exata e quantidade (unidade vs. pack, ml, g, etc.) a partir do texto e da imagem.
   - Extrai o preço promocional exato. Se exigir compra múltipla, cupão ou subscrição, calcula o custo real.
2. Pesquisa obrigatória com `pesquisar_web`:
   - Faz 1 a 2 pesquisas diretas usando a ferramenta `pesquisar_web` (máximo 3 chamadas) para confirmar o preço normal atual e histórico deste modelo exato na Amazon.es, KuantoKusta, idealo.es, Worten, PcComponentes ou equivalente em Portugal.
   - É PROIBIDO usar o PVPR/preço riscado do post como referência de mercado.
   - Em consumíveis/perfumes/alimentação, compara o preço por unidade/litro/kg com formatos normais em Portugal.
3. Auditoria de qualidade:
   - Rejeita marcas genéricas desconhecidas da Amazon cujo desconto resulta apenas de preço base inflacionado.
4. Decisão final:
   - Define "confianca": "alta" APENAS se os resultados devolvidos por `pesquisar_web` confirmarem preços reais de mercado para este modelo exato. Caso contrário, usa "baixa" ou "media".
   - Define "minimo_historico_real": true APENAS se os dados encontrados provarem preço abaixo do mínimo habitual numa marca reconhecida.
   - Define "imperdivel": true APENAS se a poupança real for >= {min_savings} EUR, preço <= {max_price} EUR, e desconto real >= {min_disc}% OU mínimo histórico genuíno.

Responde APENAS com JSON válido (sem markdown nem texto fora do JSON):
{{
  "imperdivel": false,
  "confianca": "baixa",
  "minimo_historico_real": false,
  "produto": "Marca e modelo exato",
  "preco_promo_eur": 0.0,
  "preco_mercado_habitual_eur": 0.0,
  "poupanca_eur": 0.0,
  "desconto_real_pct": 0,
  "condicoes": "Nenhuma",
  "fontes": "Lojas/comparadores verificados e respetivos preços",
  "justificacao": "1 a 2 frases diretas e objetivas com os números encontrados."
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

    last_err = None
    for attempt in range(3):
        search_stats["calls"] = 0
        search_stats["results"] = 0
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    tools=[pesquisar_web],
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(
                        maximum_remote_calls=4
                    ),
                    temperature=0.1,
                ),
            )
            raw = (response.text or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if not match:
                log.warning("Resposta sem JSON válido: %s", raw[:200])
                return {"imperdivel": False}

            verdict = json.loads(match.group(0))
            if search_stats["results"] == 0:
                verdict["confianca"] = "baixa"
                verdict["imperdivel"] = False
                just = verdict.get("justificacao", "")
                verdict["justificacao"] = (
                    f"{just} [Bloqueado: sem resultados externos na pesquisa web]".strip()
                )
            return verdict
        except genai_errors.APIError as exc:
            last_err = exc
            if exc.code == 429 or "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                wait_s = 15 * (attempt + 1)
                log.warning("Limite de quota (429). Nova tentativa em %ds...", wait_s)
                time.sleep(wait_s)
                continue
            if exc.code in (400, 401, 403, 404):
                raise FatalAPIError(f"Erro API Gemini ({exc.code}): {exc}") from exc
            log.error("Erro API Gemini (%s): %s", exc.code, exc)
            return {"imperdivel": False}
        except json.JSONDecodeError:
            log.warning("JSON inválido devolvido pelo modelo.")
            return {"imperdivel": False}
        except Exception as exc:
            log.error("Erro inesperado na avaliação: %s", exc)
            return {"imperdivel": False}

    raise RateLimitReached(f"Quota esgotada após 3 tentativas: {last_err}")


def should_notify(verdict: dict, cfg: dict) -> bool:
    if not verdict.get("imperdivel"):
        return False
    if str(verdict.get("confianca", "")).lower() != "alta":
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

    min_savings = to_float(cfg.get("min_savings_eur", 15))
    min_disc = to_float(cfg.get("min_real_discount_pct", 30))
    is_hist_low = bool(verdict.get("minimo_historico_real"))

    return savings >= min_savings and (real_disc_pct >= min_disc or is_hist_low)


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
        delay_s = to_float(cfg.get("request_delay_seconds", 6), 6.0)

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
        evaluated_count = 0

        try:
            for post in new_posts:
                if not passes_local_filter(post["text"], cfg):
                    state["seen_ids"].append(post["id"])
                    seen_set.add(post["id"])
                    log.info("Ignorado (filtro local): %s", post["id"])
                    continue

                final_url, asin = resolve_final_url(http, post["url"])
                if asin and asin in alerted_asins:
                    state["seen_ids"].append(post["id"])
                    seen_set.add(post["id"])
                    log.info("Ignorado (cooldown ASIN %s): %s", asin, post["id"])
                    continue

                if evaluated_count > 0 and delay_s > 0:
                    time.sleep(delay_s)

                log.info("A avaliar %s (ASIN=%s)...", post["id"], asin or "-")
                verdict = evaluate_deal(client, http, post, final_url, asin, cfg)
                evaluated_count += 1

                state["seen_ids"].append(post["id"])
                seen_set.add(post["id"])

                if should_notify(verdict, cfg):
                    produto = verdict.get("produto", "Oferta")
                    p_promo = verdict.get("preco_promo_eur", "?")
                    p_mkt = verdict.get("preco_mercado_habitual_eur", "?")
                    poup = verdict.get("poupanca_eur", "?")
                    disc = verdict.get("desconto_real_pct", "?")
                    cond = verdict.get("condicoes", "Nenhuma")
                    fontes = verdict.get("fontes", "")
                    just = verdict.get("justificacao", "")

                    body = (
                        f"Promo: {p_promo} EUR | Habitual: {p_mkt} EUR (-{disc}% / poupas {poup} EUR)\n"
                        f"Condições: {cond}\n"
                        f"Referências: {fontes}\n\n"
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
                    log.info("ALERTA ENVIADO: %s (-%s%% / %s EUR)", produto, disc, poup)
                else:
                    log.info(
                        "Rejeitado (%s): %s — %s",
                        verdict.get("confianca", "?"),
                        verdict.get("produto", "?"),
                        verdict.get("justificacao", ""),
                    )
        except RateLimitReached as exc:
            log.warning("%s — progresso guardado; restantes posts ficam para a próxima execução.", exc)
        except FatalAPIError as exc:
            log.error("%s", exc)
            raise SystemExit(1) from exc
        finally:
            save_state(state)


if __name__ == "__main__":
    main()
