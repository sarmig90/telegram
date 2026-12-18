import html
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("api_quota_tracker")

USAGE_FILE = Path(os.getenv("API_USAGE_FILE") or "vinted_api_usage.json")
MAX_DAYS_HISTORY = 14


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _today_key(now: datetime | None = None) -> str:
    return (now or _utc_now()).strftime("%Y-%m-%d")


def _empty_day() -> dict[str, Any]:
    return {
        "summary_sent": False,
        "summary_sent_at": None,
        "apify_usd_start": None,
        "apify_cu_start": None,
        "scripts": {},
        "providers": {},
        "scrapers": {},
    }


def _empty_script() -> dict[str, Any]:
    return {
        "runs": 0,
        "direct_ok": 0,
        "direct_fail": 0,
        "direct_items": 0,
        "proxy_ok": 0,
        "proxy_fail": 0,
        "proxy_items": 0,
        "apify_calls": 0,
        "apify_items": 0,
        "ai_calls": 0,
        "ai_429": 0,
    }


def _empty_provider() -> dict[str, Any]:
    return {
        "calls": 0,
        "ok": 0,
        "err_429": 0,
        "err_other": 0,
        "tokens": 0,
        "models": {},
    }


def fetch_apify_limits(apify_token: str) -> dict[str, Any] | None:
    """Consulta GET /v2/users/me/limits para obter consumo real USD e CU da conta Apify."""
    if not apify_token:
        return None
    try:
        resp = requests.get(
            "https://api.apify.com/v2/users/me/limits",
            params={"token": apify_token},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or {}
        limits = data.get("limits") or {}
        current = data.get("current") or {}
        cycle = data.get("monthlyUsageCycle") or {}
        usage_usd = float(current.get("monthlyUsageUsd") or 0.0)
        limit_usd = float(limits.get("maxMonthlyUsageUsd") or 0.0)
        return {
            "usage_usd": usage_usd,
            "limit_usd": limit_usd,
            "remaining_usd": max(0.0, limit_usd - usage_usd) if limit_usd > 0 else 0.0,
            "usage_cu": float(current.get("monthlyActorComputeUnits") or 0.0),
            "limit_cu": float(limits.get("maxMonthlyActorComputeUnits") or 0.0),
            "cycle_start": cycle.get("startAt"),
            "cycle_end": cycle.get("endAt"),
        }
    except Exception as exc:
        log.warning("Falha ao consultar limites da Apify: %s", exc)
        return None


def fetch_openrouter_key_info(api_key: str) -> dict[str, Any] | None:
    """Consulta GET https://openrouter.ai/api/v1/key para consumo diário e limites da chave."""
    if not api_key:
        return None
    try:
        resp = requests.get(
            "https://openrouter.ai/api/v1/key",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or {}
        return {
            "usage_daily": data.get("usage_daily"),
            "usage": data.get("usage"),
            "limit": data.get("limit"),
            "limit_remaining": data.get("limit_remaining"),
            "free_daily_requests": data.get("free_model_daily_requests"),
            "is_free_tier": data.get("is_free_tier"),
        }
    except Exception as exc:
        log.warning("Falha ao consultar chave OpenRouter: %s", exc)
        return None


class QuotaTracker:
    """Regista chamadas e consumo de APIs por dia (partilhado entre todos os scripts Vinted)."""

    def __init__(
        self,
        script_name: str,
        usage_file: Path | None = None,
        apify_token: str = "",
        dry_run: bool = False,
    ) -> None:
        self.script_name = script_name
        self.usage_file = usage_file or USAGE_FILE
        self.apify_token = apify_token
        self.dry_run = dry_run
        self.today = _today_key()
        self.data = self._load()
        day = self._day()
        day.setdefault("scrapers", {})
        s_rec = day["scripts"].setdefault(self.script_name, _empty_script())
        for k in ("direct_ok", "direct_fail", "direct_items", "proxy_ok", "proxy_fail", "proxy_items"):
            s_rec.setdefault(k, 0)
        s_rec["runs"] += 1

        if not self.dry_run and self.apify_token and day.get("apify_usd_start") is None:
            snap = fetch_apify_limits(self.apify_token)
            if snap is not None:
                day["apify_usd_start"] = snap["usage_usd"]
                day["apify_cu_start"] = snap["usage_cu"]

    def _load(self) -> dict[str, Any]:
        if self.usage_file.exists():
            try:
                loaded = json.loads(self.usage_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("days"), dict):
                    return loaded
            except Exception as exc:
                log.warning("Falha ao ler %s (%s); a iniciar novo registo.", self.usage_file, exc)
        return {"days": {}}

    def _day(self) -> dict[str, Any]:
        return self.data["days"].setdefault(self.today, _empty_day())

    def get_today_apify_calls(self, script_name: str | None = None) -> int:
        scripts = self._day().get("scripts") or {}
        if script_name:
            return int((scripts.get(script_name) or {}).get("apify_calls", 0))
        return sum(int(s.get("apify_calls", 0)) for s in scripts.values())

    def record_direct(self, items_returned: int = 0, ok: bool = True) -> None:
        day = self._day()
        s_rec = day["scripts"].setdefault(self.script_name, _empty_script())
        for k in ("direct_ok", "direct_fail", "direct_items"):
            s_rec.setdefault(k, 0)
        if ok:
            s_rec["direct_ok"] += 1
            s_rec["direct_items"] += max(0, int(items_returned))
        else:
            s_rec["direct_fail"] += 1

    def record_scraper(self, provider: str, items_returned: int = 0, ok: bool = True) -> None:
        day = self._day()
        scrapers = day.setdefault("scrapers", {})
        rec = scrapers.setdefault(provider.lower().strip(), {"ok": 0, "fail": 0, "items": 0})
        s_rec = day["scripts"].setdefault(self.script_name, _empty_script())
        for k in ("proxy_ok", "proxy_fail", "proxy_items"):
            s_rec.setdefault(k, 0)
        if ok:
            rec["ok"] += 1
            rec["items"] += max(0, int(items_returned))
            s_rec["proxy_ok"] += 1
            s_rec["proxy_items"] += max(0, int(items_returned))
        else:
            rec["fail"] += 1
            s_rec["proxy_fail"] += 1

    def record_apify(self, items_returned: int = 0) -> None:
        day = self._day()
        s_rec = day["scripts"].setdefault(self.script_name, _empty_script())
        s_rec["apify_calls"] += 1
        s_rec["apify_items"] += max(0, int(items_returned))

    def record_ai(
        self,
        provider: str,
        model: str,
        ok: bool,
        is_429: bool = False,
        tokens: int = 0,
        rpd_remaining: int | None = None,
        rpd_limit: int | None = None,
    ) -> None:
        day = self._day()
        s_rec = day["scripts"].setdefault(self.script_name, _empty_script())
        s_rec["ai_calls"] += 1
        if is_429:
            s_rec["ai_429"] += 1

        p_key = provider.lower().strip()
        p_rec = day["providers"].setdefault(p_key, _empty_provider())
        p_rec["calls"] += 1
        if ok:
            p_rec["ok"] += 1
        elif is_429:
            p_rec["err_429"] += 1
        else:
            p_rec["err_other"] += 1
        if tokens and tokens > 0:
            p_rec["tokens"] += int(tokens)

        m_key = (model or "desconhecido").strip()
        m_rec = p_rec["models"].setdefault(
            m_key, {"calls": 0, "ok": 0, "err_429": 0, "tokens": 0}
        )
        m_rec["calls"] += 1
        if ok:
            m_rec["ok"] += 1
        elif is_429:
            m_rec["err_429"] += 1
        if tokens and tokens > 0:
            m_rec["tokens"] += int(tokens)

        if rpd_remaining is not None:
            p_rec["last_rpd_remaining"] = int(rpd_remaining)
            p_rec["last_rpd_model"] = m_key
        if rpd_limit is not None:
            p_rec["last_rpd_limit"] = int(rpd_limit)

    def should_send_daily_summary(
        self, force: bool = False, min_utc_hour: int = 22, now: datetime | None = None
    ) -> bool:
        if force:
            return True
        now_dt = now or _utc_now()
        if now_dt.hour < min_utc_hour:
            return False
        return not bool(self._day().get("summary_sent"))

    def mark_summary_sent(self) -> None:
        day = self._day()
        day["summary_sent"] = True
        day["summary_sent_at"] = _utc_now().isoformat()

    def build_daily_summary_html(
        self,
        apify_token: str = "",
        extra_apify_tokens: list[str] | None = None,
        openrouter_key: str = "",
        now: datetime | None = None,
    ) -> str:
        now_dt = now or _utc_now()
        day = self._day()
        scripts = day.get("scripts") or {}
        providers = day.get("providers") or {}
        scrapers = day.get("scrapers") or {}

        total_direct_ok = sum(int(s.get("direct_ok", 0)) for s in scripts.values())
        total_direct_fail = sum(int(s.get("direct_fail", 0)) for s in scripts.values())
        total_direct_items = sum(int(s.get("direct_items", 0)) for s in scripts.values())
        total_apify_calls = sum(int(s.get("apify_calls", 0)) for s in scripts.values())
        total_apify_items = sum(int(s.get("apify_items", 0)) for s in scripts.values())

        lines = [
            f"<b>📡 RESUMO DIÁRIO DE QUOTAS API — {now_dt.strftime('%d/%m/%Y')}</b>",
            "",
        ]

        # 1. Recolha Vinted (Direto + Unblockers gratuitos + Apify)
        lines.append("<b>🕷️ Recolha Vinted</b>")
        if total_direct_ok > 0 or total_direct_fail > 0:
            lines.append(
                f"• <b>Direto gratuito ($0):</b> {total_direct_ok} ok / {total_direct_fail} bloqueado(s) "
                f"({total_direct_items} anúncios)"
            )
        for s_key, s_label in (("zenrows", "ZenRows"), ("scrapingant", "ScrapingAnt"), ("scrapedo", "Scrape.do")):
            s_stat = scrapers.get(s_key)
            if s_stat and (s_stat.get("ok", 0) > 0 or s_stat.get("fail", 0) > 0):
                lines.append(
                    f"• <b>{s_label} (free):</b> {s_stat['ok']} ok / {s_stat['fail']} falhas ({s_stat['items']} anúncios)"
                )

        lines.append(
            f"• <b>Apify hoje:</b> {total_apify_calls} chamada(s) ({total_apify_items} anúncios lidos)"
        )

        primary_tok = apify_token or self.apify_token
        all_tokens = [t for t in [primary_tok] + list(extra_apify_tokens or []) if t]
        for idx, tok in enumerate(all_tokens, start=1):
            snap = fetch_apify_limits(tok)
            lbl = "Conta 1" if len(all_tokens) > 1 else "Mensal real"
            if len(all_tokens) > 1 and idx > 1:
                lbl = f"Conta {idx}"
            if snap:
                u_usd = snap["usage_usd"]
                l_usd = snap["limit_usd"]
                pct = (u_usd / l_usd * 100.0) if l_usd > 0 else 0.0
                today_usd_str = ""
                if idx == 1 and day.get("apify_usd_start") is not None:
                    delta_usd = max(0.0, u_usd - float(day["apify_usd_start"]))
                    today_usd_str = f" (~${delta_usd:.3f} hoje)"
                cycle_end = (snap.get("cycle_end") or "")[:10]
                cycle_str = f" · renova {cycle_end}" if cycle_end else ""
                lines.append(
                    f"• <b>{lbl}:</b> ${u_usd:.2f} / ${l_usd:.2f} ({pct:.1f}%){today_usd_str}{cycle_str}"
                )
                if idx == 1 and l_usd > 0 and cycle_end:
                    try:
                        end_dt = datetime.fromisoformat(cycle_end).replace(tzinfo=timezone.utc)
                        days_left = max(1, (end_dt - now_dt).days)
                        rem_usd = max(0.0, l_usd - u_usd)
                        daily_budget = rem_usd / days_left
                        warn = ""
                        if day.get("apify_usd_start") is not None and (u_usd - float(day["apify_usd_start"])) > daily_budget * 1.2:
                            warn = " ⚠️ ritmo acima do teto mensal"
                        lines.append(
                            f"• <b>Saldo restante:</b> ${rem_usd:.2f} ({days_left}d · ~${daily_budget:.3f}/dia){warn}"
                        )
                    except ValueError:
                        pass
                if snap["limit_cu"] > 0 and snap["usage_cu"] > 0:
                    lines.append(
                        f"• <b>Compute Units:</b> {snap['usage_cu']:.2f} / {snap['limit_cu']:.0f} CU"
                    )
            else:
                lines.append(f"• <i>{lbl}: saldo indisponível</i>")

        # 2. IA (Gemini / Groq / OpenRouter)
        lines.append("")
        lines.append("<b>🤖 Modelos IA (consumo de hoje)</b>")
        any_ai = False
        for pname, label in (("gemini", "Gemini"), ("groq", "Groq"), ("openrouter", "OpenRouter")):
            p_rec = providers.get(pname)
            if not p_rec or p_rec.get("calls", 0) == 0:
                continue
            any_ai = True
            calls = int(p_rec["calls"])
            ok = int(p_rec["ok"])
            e429 = int(p_rec["err_429"])
            tok = int(p_rec.get("tokens", 0))
            tok_str = f" | {tok:,} tokens".replace(",", " ") if tok > 0 else ""
            err_str = f" | ⚠️ {e429}× 429" if e429 > 0 else ""
            lines.append(f"• <b>{label}:</b> {calls} req ({ok} ok{err_str}){tok_str}")

            models = p_rec.get("models") or {}
            top_models = sorted(models.items(), key=lambda kv: kv[1].get("calls", 0), reverse=True)[:3]
            if top_models:
                m_parts = [
                    f"{html.escape(m)} ({d['calls']}×"
                    + (f", {d['err_429']}×429" if d.get("err_429") else "")
                    + ")"
                    for m, d in top_models
                ]
                lines.append(f"  <i>Modelos: {', '.join(m_parts)}</i>")

            if pname == "groq" and p_rec.get("last_rpd_remaining") is not None:
                rem = p_rec["last_rpd_remaining"]
                lim = p_rec.get("last_rpd_limit")
                m_ref = html.escape(str(p_rec.get("last_rpd_model") or ""))
                lim_str = f"/{lim}" if lim else ""
                lines.append(f"  <i>Quota RPD restante ({m_ref}): {rem}{lim_str}</i>")

        if not any_ai:
            lines.append("• Sem chamadas IA registadas hoje.")

        or_info = fetch_openrouter_key_info(openrouter_key)
        if or_info:
            f_req = or_info.get("free_daily_requests")
            u_day = or_info.get("usage_daily")
            rem = or_info.get("limit_remaining")
            parts = []
            if isinstance(f_req, dict):
                used = f_req.get("used")
                lim = f_req.get("limit")
                rem_req = f_req.get("remaining")
                if used is not None and lim is not None:
                    rem_txt = f" (restam {rem_req})" if rem_req is not None else ""
                    parts.append(f"free hoje: {used}/{lim}{rem_txt}")
                elif used is not None:
                    parts.append(f"free hoje: {used} req")
            elif f_req is not None:
                parts.append(f"free hoje: {f_req} req")
            if u_day is not None and float(u_day) > 0:
                parts.append(f"gasto hoje: ${float(u_day):.4f}")
            if rem is not None:
                parts.append(f"restante chave: ${float(rem):.2f}")
            if parts:
                lines.append(f"• <b>OpenRouter (estado chave):</b> {' · '.join(parts)}")

        # 3. Detalhe por workflow
        if scripts:
            lines.append("")
            lines.append("<b>⚙️ Por Script</b>")
            labels = {
                "vinted_deals": "Radar Compras",
                "vinted_clearance": "Gestor Vendas",
            }
            for sname, srec in sorted(scripts.items()):
                lbl = labels.get(sname, sname)
                extras = []
                if srec.get("direct_ok"):
                    extras.append(f"{srec['direct_ok']} direto")
                if srec.get("proxy_ok"):
                    extras.append(f"{srec['proxy_ok']} free-proxy")
                extras.append(f"{srec.get('apify_calls', 0)} Apify")
                extras.append(
                    f"{srec.get('ai_calls', 0)} IA"
                    + (f" ({srec['ai_429']}×429)" if srec.get("ai_429") else "")
                )
                lines.append(
                    f"• <b>{html.escape(lbl)}:</b> {srec.get('runs', 0)} corridas | " + " | ".join(extras)
                )

        return "\n".join(lines)

    def save(self) -> None:
        if self.dry_run:
            return
        days = self.data.get("days") or {}
        if len(days) > MAX_DAYS_HISTORY:
            keep_keys = sorted(days.keys(), reverse=True)[:MAX_DAYS_HISTORY]
            self.data["days"] = {k: days[k] for k in sorted(keep_keys)}
        tmp = self.usage_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.usage_file)
