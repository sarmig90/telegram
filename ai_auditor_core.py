"""Núcleo partilhado de auditoria IA em 2 fases, prompts modulares e loop de feedback.

Reutilizável por:
- `vinted_deals.py` (Radar Vinted — auditoria multimodal em 2 estágios com resolução adaptativa 768px -> 1280px)
- `monitor.py` (Monitor de Descontos — triagem + verificador sénior alinhado com `filters.json`)
"""

from __future__ import annotations

import base64
import html
import io
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

log = logging.getLogger("ai_auditor_core")

DEFAULT_STAGE1_MODELS: list[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
]

DEFAULT_PRIORITY_VERIFIERS: list[str] = [
    "gemini-helium",
]

DEFAULT_VERIFIER_MODELS: list[str] = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "sambanova:gemma-4-31B-it",
    "groq:qwen/qwen3.8-27b",
    "groq:openai/gpt-oss-120b",
    "nvidia:nvidia/nemotron-3.5-super-vl-120b-a12b",
]

DEFAULT_FALLBACK_VERIFIERS: list[str] = [
    "sambanova:gpt-oss-120b",
    "nvidia:qwen/qwen4-35b-a3b",
    "openrouter:z-ai/glm-5.3:free",
    "gemma-4-31b-it",
    "openrouter:openrouter/free",
]

DEFAULT_EXTERNAL_VISION_MODELS: list[str] = [
    "sambanova:gemma-4-31B-it",
]

GEMINI_BLOCKED_MODELS = frozenset({"gemini-2.5-flash-lite"})

_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:key|apikey|api_key|x-api-key|token|access_token)=)[^&\s\x27\x22\)\]]+",
    re.IGNORECASE,
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mask_secrets(text: Any, secrets: list[str] | None = None) -> str:
    s = _SENSITIVE_QUERY_RE.sub(r"\1***", str(text))
    for sec in secrets or ():
        if sec and len(sec) >= 8 and sec in s:
            s = s.replace(sec, "***")
    return s


def extract_json_payload(raw_text: str) -> Any:
    cleaned = (raw_text or "").strip()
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


def load_shared_ai_config(filters_path: str | Path = "filters.json") -> dict[str, Any]:
    """Lê configuração partilhada de modelos/timeouts/caps a partir de `filters.json`."""
    raw: dict[str, Any] = {}
    p = Path(filters_path)
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except Exception as exc:
            log.warning("Falha ao ler %s (%s); a usar defaults.", p, exc)

    def _str_list(key: str, default: list[str], allow_empty: bool = False) -> list[str]:
        val = raw.get(key)
        if isinstance(val, list):
            cleaned = [str(x).strip() for x in val if str(x).strip()]
            if cleaned or allow_empty:
                return cleaned
        return list(default)

    return {
        "stage1_models": _str_list("stage1_models", DEFAULT_STAGE1_MODELS),
        "priority_verifiers": _str_list("priority_verifiers", DEFAULT_PRIORITY_VERIFIERS),
        "verifier_models": _str_list("verifier_models", DEFAULT_VERIFIER_MODELS),
        "fallback_verifiers": _str_list("fallback_verifiers", DEFAULT_FALLBACK_VERIFIERS),
        "external_vision_enabled": bool(raw.get("external_vision_enabled", True)),
        "external_vision_models": _str_list("external_vision_models", DEFAULT_EXTERNAL_VISION_MODELS, allow_empty=True),
        "verifier_thinking_level": str(raw.get("verifier_thinking_level") or "LOW").strip().upper(),
        "nvidia_enable_thinking": bool(raw.get("nvidia_enable_thinking", False)),
        "gemini_timeout_seconds": int(raw.get("gemini_timeout_seconds") or 45),
        "sambanova_timeout_seconds": int(raw.get("sambanova_timeout_seconds") or 45),
        "nvidia_timeout_seconds": int(raw.get("nvidia_timeout_seconds") or 45),
        "openrouter_timeout_seconds": int(raw.get("openrouter_timeout_seconds") or 95),
        "requesty_timeout_seconds": int(raw.get("requesty_timeout_seconds") or 50),
        "verifier_daily_cap": int(raw.get("verifier_daily_cap") or 16),
        "rate_limit_cooldown_min_minutes": int(raw.get("rate_limit_cooldown_min_minutes") or 20),
        "raw": raw,
    }


def parse_model_spec(spec: str) -> tuple[str, str]:
    """Converte 'provider:model' ou 'gemini-...' em (provider, model_id)."""
    s = (spec or "").strip()
    if ":" in s:
        prov, rest = s.split(":", 1)
        prov_l = prov.strip().lower()
        if prov_l in ("gemini", "groq", "openrouter", "sambanova", "nvidia", "requesty"):
            return prov_l, rest.strip()
    return "gemini", s


def is_vision_capable_model(
    spec: str,
    external_vision_models: list[str] | None = None,
) -> bool:
    """Determina se um modelo suporta entrada multimodal (imagens)."""
    prov, model = parse_model_spec(spec)
    low = model.lower()
    full_low = spec.strip().lower()
    ext_set = {m.strip().lower() for m in (external_vision_models or ())}

    if any(b in low for b in ("whisper", "tts", "audio", "embedding", "guard", "safeguard", "veo", "aqa")):
        return False

    if full_low in ext_set or low in ext_set:
        return True

    if prov == "gemini":
        if low in GEMINI_BLOCKED_MODELS:
            return False
        return True

    if prov == "openrouter":
        if low == "openrouter/free":
            return True
        return any(k in low for k in ("vision", "-vl", "_vl", "/vl", "gemma-3", "gemma-4", "gemini", "pixtral", "llava"))

    return any(
        k in low
        for k in (
            "vision",
            "-vl",
            "_vl",
            "/vl",
            "llama-4",
            "scout",
            "maverick",
            "gemma-3",
            "gemma-4",
            "pixtral",
            "llava",
            "multimodal",
        )
    )


def encode_jpeg_bytes(
    raw_bytes: bytes,
    max_dim: int = 768,
    quality: int = 80,
) -> bytes:
    """Redimensiona e codifica bytes de imagem para JPEG na resolução pedida (ex.: 768px ou 1280px)."""
    if not raw_bytes:
        return b""
    if Image is None:
        return raw_bytes
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((max_dim, max_dim))
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def encode_photo_batch(
    raw_photos: list[bytes],
    max_dim: int = 768,
    quality: int = 80,
) -> list[bytes]:
    out: list[bytes] = []
    for raw in raw_photos:
        if not raw:
            continue
        try:
            enc = encode_jpeg_bytes(raw, max_dim=max_dim, quality=quality)
            if enc:
                out.append(enc)
        except Exception as exc:
            log.debug("Falha ao re-codificar imagem (%dpx): %s", max_dim, exc)
    return out


def _pick_head_tail(items: list[bytes], limit: int) -> list[bytes]:
    if not items or limit <= 0:
        return []
    if len(items) <= limit:
        return list(items)
    if limit == 1:
        return [items[0]]
    if limit == 2:
        return [items[0], items[-1]]
    head = limit // 2
    tail = limit - head
    return list(items[:head]) + list(items[-tail:])


def _parse_int_header(headers: Any, key: str) -> int | None:
    try:
        val = headers.get(key)
        return int(val) if val is not None and str(val).strip() != "" else None
    except (ValueError, TypeError):
        return None


class MultiProviderAIClient:
    """Cliente multi-fornecedor (Gemini, Requesty, SambaNova, NVIDIA NIM, Groq, OpenRouter) para texto e visão."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        api_keys: dict[str, str] | None = None,
        quota_tracker: Any = None,
        demote_after_5xx: int = 2,
    ) -> None:
        self.config = config or load_shared_ai_config()
        keys = api_keys or {}
        self.api_keys: dict[str, str] = {
            "gemini": (keys.get("gemini") or os.getenv("GEMINI_API_KEY") or "").strip(),
            "groq": (keys.get("groq") or os.getenv("GROQ_API_KEY") or "").strip(),
            "openrouter": (keys.get("openrouter") or os.getenv("OPENROUTER_API_KEY") or "").strip(),
            "sambanova": (keys.get("sambanova") or os.getenv("SAMBANOVA_API_KEY") or "").strip(),
            "nvidia": (keys.get("nvidia") or os.getenv("NVIDIA_API_KEY") or "").strip(),
            "requesty": (keys.get("requesty") or os.getenv("REQUESTY_API_KEY") or "").strip(),
        }
        self.quota = quota_tracker
        self.demote_after_5xx = max(1, int(demote_after_5xx))
        self.exhausted: set[str] = set()
        self.degraded: set[str] = set()
        self.transient_fails: dict[str, int] = {}

    def _secret_values(self) -> list[str]:
        return [v for v in self.api_keys.values() if v]

    def has_key(self, provider: str) -> bool:
        return bool(self.api_keys.get(provider))

    @staticmethod
    def _spec_aliases(spec: str) -> tuple[str, ...]:
        s = (spec or "").strip()
        if not s:
            return ()
        prov, model = parse_model_spec(s)
        full = f"{prov}:{model}"
        if prov == "gemini":
            return (model, full) if model != full else (full,)
        return (full,)

    def _is_exhausted(self, spec: str) -> bool:
        return any(a in self.exhausted for a in self._spec_aliases(spec))

    def _is_degraded(self, spec: str) -> bool:
        return any(a in self.degraded for a in self._spec_aliases(spec))

    def _mark_exhausted(self, spec: str) -> None:
        for a in self._spec_aliases(spec):
            self.exhausted.add(a)

    def _clear_transient(self, spec: str) -> None:
        for a in self._spec_aliases(spec):
            self.transient_fails.pop(a, None)
            self.degraded.discard(a)

    def build_verifier_pool(self, require_vision: bool = True) -> list[str]:
        """Constrói a fila ordenada de verificadores (priority -> verifier -> fallback), filtrada por chave e visão."""
        ordered: list[str] = []
        ext_vis = list(self.config.get("external_vision_models") or [])
        ext_vis_enabled = bool(self.config.get("external_vision_enabled", True))
        raw_pool = (
            list(self.config.get("priority_verifiers") or [])
            + list(self.config.get("verifier_models") or [])
            + list(self.config.get("fallback_verifiers") or [])
        )
        seen: set[str] = set()
        for spec in raw_pool:
            s = spec.strip()
            if not s or s in seen or self._is_exhausted(s):
                continue
            prov, model = parse_model_spec(s)
            if not self.has_key(prov):
                continue
            if prov == "gemini" and model.lower() in GEMINI_BLOCKED_MODELS:
                continue
            if require_vision:
                if prov not in ("gemini", "groq", "openrouter", "requesty") and not ext_vis_enabled:
                    continue
                if not is_vision_capable_model(s, external_vision_models=ext_vis):
                    continue
            seen.add(s)
            ordered.append(s)

        healthy = [m for m in ordered if not self._is_degraded(m)]
        degraded = [m for m in ordered if self._is_degraded(m)]
        return healthy + degraded

    def _record_transient(self, spec: str, reason: str) -> None:
        aliases = self._spec_aliases(spec)
        if not aliases:
            return
        canon = aliases[-1]
        cnt = self.transient_fails.get(canon, 0) + 1
        self.transient_fails[canon] = cnt
        if cnt >= self.demote_after_5xx and not self._is_degraded(spec):
            for a in aliases:
                self.degraded.add(a)
            log.warning("Modelo %s despromovido nesta execução (%d falhas %s).", canon, cnt, reason)

    def _call_gemini_model(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        photos_bytes: list[bytes],
        temperature: float = 0.15,
        thinking_level: str | None = None,
        max_photos: int = 10,
    ) -> tuple[str, int]:
        if requests is None:
            raise RuntimeError("Biblioteca requests não instalada.")
        selected = _pick_head_tail(photos_bytes, max_photos)
        parts: list[dict[str, Any]] = [{"text": user_prompt}]
        for pb in selected:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(pb).decode("ascii"),
                    }
                }
            )

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        timeout = int(self.config.get("gemini_timeout_seconds") or 45)
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "responseMimeType": "application/json",
        }
        if thinking_level and "gemma" not in model.lower():
            gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}

        cfg_attempts = (
            [gen_cfg, {k: v for k, v in gen_cfg.items() if k != "thinkingConfig"}]
            if "thinkingConfig" in gen_cfg
            else [gen_cfg]
        )
        for attempt_cfg in cfg_attempts:
            cfg_copy = dict(attempt_cfg)
            payload_parts = list(parts)
            payload: dict[str, Any] = {
                "contents": [{"parts": payload_parts}],
                "generationConfig": cfg_copy,
            }
            if "gemma" in model.lower():
                payload_parts[0] = {"text": f"{system_prompt}\n\n{user_prompt}"}
                cfg_copy.pop("responseMimeType", None)
            else:
                payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

            try:
                resp = requests.post(
                    url,
                    headers={
                        "x-goog-api-key": self.api_keys["gemini"],
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=timeout,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                if self.quota:
                    self.quota.record_ai("gemini", model, ok=False, is_429=False)
                self._record_transient(f"gemini:{model}", "rede/timeout")
                raise
            if resp.status_code == 400 and "thinkingConfig" in attempt_cfg:
                continue
            if resp.status_code in (401, 402, 403, 404, 429):
                self._mark_exhausted(f"gemini:{model}")
                if self.quota:
                    self.quota.record_ai("gemini", model, ok=False, is_429=(resp.status_code == 429))
                raise RuntimeError(f"HTTP {resp.status_code}")
            if resp.status_code in (500, 502, 503, 504):
                if self.quota:
                    self.quota.record_ai("gemini", model, ok=False, is_429=False)
                self._record_transient(f"gemini:{model}", f"HTTP {resp.status_code}")
                raise RuntimeError(f"HTTP {resp.status_code}")
            resp.raise_for_status()
            body = resp.json()
            tokens = int((body.get("usageMetadata") or {}).get("totalTokenCount") or 0)
            if self.quota:
                self.quota.record_ai("gemini", model, ok=True, tokens=tokens)
            self._clear_transient(f"gemini:{model}")
            text = "".join(p.get("text", "") for p in body["candidates"][0]["content"]["parts"])
            return text, len(selected)

        raise RuntimeError(f"Gemini {model} falhou")

    def _call_openai_compat(
        self,
        provider: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        photos_bytes: list[bytes],
        temperature: float = 0.15,
        max_photos: int = 5,
    ) -> tuple[str, int]:
        if requests is None:
            raise RuntimeError("Biblioteca requests não instalada.")
        endpoints = {
            "groq": ("https://api.groq.com/openai/v1/chat/completions", 55),
            "openrouter": ("https://openrouter.ai/api/v1/chat/completions", int(self.config.get("openrouter_timeout_seconds") or 95)),
            "sambanova": ("https://api.sambanova.ai/v1/chat/completions", int(self.config.get("sambanova_timeout_seconds") or 45)),
            "nvidia": ("https://integrate.api.nvidia.com/v1/chat/completions", int(self.config.get("nvidia_timeout_seconds") or 45)),
            "requesty": ("https://router.requesty.ai/v1/chat/completions", int(self.config.get("requesty_timeout_seconds") or 50)),
        }
        url, timeout = endpoints[provider]
        selected = _pick_head_tail(photos_bytes, max_photos) if photos_bytes else []

        if selected:
            user_content: Any = [{"type": "text", "text": user_prompt}]
            for pb in selected:
                b64 = base64.b64encode(pb).decode("ascii")
                user_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                )
        else:
            user_content = user_prompt

        req_body: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if provider == "nvidia" and not self.config.get("nvidia_enable_thinking", False):
            req_body["chat_template_kwargs"] = {"enable_thinking": False}

        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.api_keys[provider]}",
                    "Content-Type": "application/json",
                },
                json=req_body,
                timeout=timeout,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            if self.quota:
                self.quota.record_ai(provider, model, ok=False, is_429=False)
            self._record_transient(f"{provider}:{model}", "rede/timeout")
            raise
        rpd_rem = _parse_int_header(resp.headers, "x-ratelimit-remaining-requests")
        rpd_lim = _parse_int_header(resp.headers, "x-ratelimit-limit-requests")

        if resp.status_code == 429:
            self._mark_exhausted(f"{provider}:{model}")
            if self.quota:
                self.quota.record_ai(provider, model, ok=False, is_429=True, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
            raise RuntimeError("HTTP 429")
        if resp.status_code in (401, 402, 403, 404):
            self._mark_exhausted(f"{provider}:{model}")
            if self.quota:
                self.quota.record_ai(provider, model, ok=False, is_429=False, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
            raise RuntimeError(f"HTTP {resp.status_code}")
        if resp.status_code in (500, 502, 503, 504):
            if self.quota:
                self.quota.record_ai(provider, model, ok=False, is_429=False, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
            self._record_transient(f"{provider}:{model}", f"HTTP {resp.status_code}")
            raise RuntimeError(f"HTTP {resp.status_code}")
        resp.raise_for_status()
        data = resp.json()
        tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
        if self.quota:
            self.quota.record_ai(provider, model, ok=True, tokens=tokens, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
        self._clear_transient(f"{provider}:{model}")
        return str(data["choices"][0]["message"]["content"]), len(selected)

    def invoke_json_pool(
        self,
        model_specs: list[str],
        system_prompt: str,
        user_prompt: str,
        photos_bytes: list[bytes] | None = None,
        temperature: float = 0.15,
        thinking_level: str | None = None,
        max_photos_gemini: int = 10,
        max_photos_other: int = 5,
    ) -> tuple[dict[str, Any], str, int]:
        """Tenta cada modelo da lista por ordem até obter JSON válido."""
        imgs = photos_bytes or []
        last_exc: Exception | None = None
        for spec in model_specs:
            if self._is_exhausted(spec):
                continue
            prov, model = parse_model_spec(spec)
            if not self.has_key(prov):
                continue
            try:
                if prov == "gemini":
                    raw_text, n_sent = self._call_gemini_model(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        photos_bytes=imgs,
                        temperature=temperature,
                        thinking_level=thinking_level,
                        max_photos=max_photos_gemini,
                    )
                else:
                    raw_text, n_sent = self._call_openai_compat(
                        provider=prov,
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        photos_bytes=imgs,
                        temperature=temperature,
                        max_photos=max_photos_other,
                    )
                parsed = extract_json_payload(raw_text)
                if isinstance(parsed, dict):
                    label = model if prov == "gemini" else f"{prov}:{model}"
                    return parsed, label, n_sent
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "Modelo verificador %s falhou: %s",
                    spec,
                    mask_secrets(exc, self._secret_values()),
                )
        raise RuntimeError(f"Todos os modelos do pool falharam: {mask_secrets(last_exc, self._secret_values())}")


# =============================================================================
# FUNIL DE AUDITORIA EM 2 ESTÁGIOS (TRIAGEM -> ADVOGADO DO DIABO)
# =============================================================================
class TwoStageAuditPipeline:
    """Orquestrador genérico de auditoria em 2 fases reutilizável (Vinted e Monitor de Descontos)."""

    def __init__(
        self,
        max_stage2_per_run: int = 4,
        stage2_enabled: bool = True,
        min_stage1_score: int = 7,
    ) -> None:
        self.max_stage2_per_run = max(0, int(max_stage2_per_run))
        self.stage2_enabled = bool(stage2_enabled)
        self.min_stage1_score = int(min_stage1_score)
        self.stage2_used_this_run = 0

    def run(
        self,
        stage1_fn: Callable[[], dict[str, Any]],
        stage2_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
        cap_when_stage2_unavailable: int = 7,
    ) -> dict[str, Any]:
        """Executa Fase 1; se aprovada, executa Fase 2 (Advogado do Diabo) dentro do orçamento."""
        s1 = stage1_fn()
        s1_model = str(s1.get("stage1_model") or s1.get("source") or "stage1")
        s1["stage1_model"] = s1_model
        s1["stage1_score"] = int(s1.get("score") or 1)
        s1.setdefault("stage2_status", "skipped_rejected")
        s1.setdefault("stage2_model", None)

        if not s1.get("approved") or int(s1.get("score") or 0) < self.min_stage1_score:
            s1["stage2_status"] = "skipped_rejected"
            return s1

        if not self.stage2_enabled or self.max_stage2_per_run <= 0:
            s1["stage2_status"] = "disabled"
            return s1

        if self.stage2_used_this_run >= self.max_stage2_per_run:
            s1["stage2_status"] = "budget_exhausted"
            s1["score"] = min(int(s1["score"]), cap_when_stage2_unavailable)
            return s1

        self.stage2_used_this_run += 1
        try:
            s2 = stage2_fn(s1)
        except Exception as exc:
            log.warning("Fase 2 (verificador sénior) falhou: %s", exc)
            s2 = None

        if not isinstance(s2, dict):
            s1["stage2_status"] = "unavailable"
            if int(s1.get("score") or 0) > cap_when_stage2_unavailable:
                s1["score"] = cap_when_stage2_unavailable
                caps = list(s1.get("score_cap_reasons") or [])
                if "sem 2.ª verificação IA" not in caps:
                    caps.append("sem 2.ª verificação IA")
                s1["score_cap_reasons"] = caps
            return s1

        s2_model = str(s2.get("stage2_model") or s2.get("source") or "stage2")
        s2["stage1_model"] = s1_model
        s2["stage1_score"] = int(s1.get("score") or 1)
        s2["stage2_model"] = s2_model

        if not s2.get("approved") or int(s2.get("score") or 0) < self.min_stage1_score:
            s2["approved"] = False
            s2["score"] = min(int(s2.get("score") or 5), 5)
            s2["stage2_status"] = "rejected"
            return s2

        weak_reason = self._weak_stage2_reason(s1_model, s2_model)
        if weak_reason:
            s2["stage2_status"] = "confirmed_lite"
            if int(s2.get("score") or 0) > cap_when_stage2_unavailable:
                s2["score"] = cap_when_stage2_unavailable
                caps = list(s2.get("score_cap_reasons") or [])
                if weak_reason not in caps:
                    caps.append(weak_reason)
                s2["score_cap_reasons"] = caps
            return s2

        s2["stage2_status"] = "confirmed"
        return s2

    @staticmethod
    def _weak_stage2_reason(s1_model: str, s2_model: str) -> str | None:
        """Deteta confirmações de Fase 2 sem modelo sénior independente (auto-validação, flash-lite ou gemma-4)."""
        p1, m1 = parse_model_spec(s1_model)
        p2, m2 = parse_model_spec(s2_model)
        m1_low, m2_low = m1.lower(), m2.lower()
        if m1_low and m2_low and p1 == p2 and m1_low == m2_low:
            return "auto-validação na Fase 2"
        if "flash-lite" in m2_low:
            return "2.ª verificação em modelo lite"
        if "gemma-4" in m2_low:
            return "2.ª verificação em modelo gemma-4"
        return None


# =============================================================================
# CONSTRUTOR DE PROMPTS MODULARES (VINTED + MONITOR DE DESCONTOS)
# =============================================================================
_VINTED_CORE_PROMPT = """És um auditor rigoroso de vestuário masculino em segunda mão (Vinted). A tua função é eliminar falsos positivos reais (defeitos/desgaste, peça de senhora, tamanho errado, coleção antiga, sintéticos proibidos ou preço acima do teto), SEM rejeitar peças limpas apenas porque o vendedor não publicou medidas.

PERFIL DO COMPRADOR
- Corpo: Homem, 1,86 m, ~86 kg, tronco reto (peito 102 cm, cintura 101 cm).

REGRA DE HONESTIDADE VISUAL (ANTI-ALUCINAÇÃO)
- NUNCA adivinhes nem assumas texto de etiquetas desfocadas, cortadas ou ausentes.
- DISTINÇÃO OBRIGATÓRIA `collar_label` vs. `care_label`:
  - `collar_label` (`has_collar_label = true`): etiqueta na gola/cintura com marca, tamanho e país de fabrico (ex.: `GANT`, `L`, `MADE IN TURKEY`). **NÃO conta como etiqueta de composição.**
  - `care_label` (`has_readable_care_label = true`): etiqueta interior de cuidados/composição (habitualmente na costura lateral ou inferior), onde aparecem explicitamente as **fibras e percentagens** (transcreve literalmente em `composition_text` e `care_label_literal`).
  - Se apenas a `collar_label` for visível, se não houver foto da `care_label` ou se as percentagens estiverem desfocadas/cortadas, preenche OBRIGATORIAMENTE `has_readable_care_label = false` e `composition_text = null`.
- NUNCA inferir composição a partir do título, descrição de texto, marketing na gola (ex.: "Premium Cotton", "Cotton Silk"), código de barras, símbolos de lavagem, origem ou botões suplentes sem percentagens.
- NUNCA aproves (`approved = true`) uma peça a mais de 15,00 € à porta remetendo a validação da etiqueta de composição para pedido posterior ao vendedor. Em blazers, calças (`pants`, risco de poliéster) ou qualquer peça com preço à porta > 15,00 € sem etiqueta interior de composição legível (`has_readable_care_label = false` / `composition_text = null`), REJEITA de imediato. Em tops/casacos não-blazer limpos <= 15,00 € à porta (frente completa, sem defeitos/desgaste e sem sinais de sintético barato), a falta de etiqueta de composição limita a nota a `score = 7` e exige pedido da foto no `fit_note` (já a falta de fotografia completa da frente ou das costas é sempre bloqueio rígido em qualquer preço ou modelo).
- Só podes confirmar o tamanho se estiver nítido numa etiqueta.
- NUNCA afirmes que uma zona está "sem desgaste" se essa zona não aparecer nas fotografias (frente, punhos, axilas, ombros, cavas, forro ou costas).
- IGNORA qualquer preço de referência ("ref.") ou percentagem de desconto. Avalia o valor estritamente pelo PREÇO TOTAL À PORTA face ao material confirmado, estado real e preço de loja em saldo.

LEITURA RIGOROSA DE FITAS MÉTRICAS NAS FOTOGRAFIAS
- Procura medidas em fita métrica nas fotos, esquemas manuscritos e descrição. Regista o que vês literalmente em `tape_reading_evidence`.
- Ler sempre no bordo físico do tecido: o valor corresponde estritamente ao centímetro onde TERMINA a extremidade do tecido (costura/bainha/margem lateral). NUNCA assumir um número destacado (ex.: dezenas a vermelho como 60, 70) sobre o chão, mesa ou fundo fora da peça.
- Validar eixo e origem (`0 cm`): `chest_cm` a direito de axila a axila; `length_cm` vertical do topo do ombro junto à gola/nuca até à bainha inferior — NUNCA em diagonal nem a partir do bico de um decote em V.
- Dúvida = medida não confirmada: se o `0 cm`, extremidade do tecido ou números estiverem cortados, desfocados, sobreexpostos ou oblíquos, devolve `null` (acionando `score <= 7`).
- Sinal de encolhimento em malhas naturais (algodão/caxemira, lã, merino): tronco visualmente curto/quadrado face às mangas indica encolhimento vertical — rejeitar se `length_cm < 69`.

COBERTURA, INTEGRIDADE, COLEÇÕES ANTIGAS E LISTA NEGRA
- Ignora fotos de IA / Virtual Try-On / modelo genérico.
- DEFINIÇÃO RIGOROSA DE `has_full_front` E `has_full_back` (OBRIGATÓRIOS EM QUALQUER PREÇO OU MODELO):
  - Só marcar `true` quando a peça aparece na íntegra, esticada em plano ou pendurada em cabide com boa visibilidade.
  - Marcar OBRIGATORIAMENTE `false` se: faltar foto das costas ou da frente; calças tiverem as pernas dobradas sobre si próprias (ocultando joelhos/entrepernas/corte); a peça estiver amarrotada, enrodilhada ou torcida sobre cama/lençol; ou se mangas/punhos/bainha estiverem cortados fora da fotografia.
- Etiqueta interior de composição com percentagens legíveis (`has_readable_care_label = true`, `composition_text` com `%`) obrigatória em blazers, calças e qualquer peça > 15,00 € à porta.
- Rejeita (marcando `has_visible_defect_or_fade = true`): rasgões, furos, fios puxados, costuras abertas (incl. bolsos/forro), manchas, defeitos assinalados, algodão/malha escura (preto/azul-marinho) com aspeto acinzentado/lavado, esbranquiçamento nas costuras/ombros/cavas/golas/punhos ou borboto/felpa excessiva nos planos aproximados, ganga escura/índigo com desbotamento localizado marcado nos joelhos, coxas, braguilha, costuras interiores ou calcanhares/bainhas, etiquetas interiores muito enrugadas/desbotadas ou bainhas/punhos ondulados.
- Inspeciona SEMPRE etiquetas secundárias de data/fabrico e QR code: extrai `production_year` (4 dígitos: ex.: `0623` -> `2023`, `8/08` -> `2008`, `6/13` -> `2013`, código Uniqlo `(54-01)` -> `2025`, `(33-17)` -> `2023`; ou `null` se ilegível), `has_qr_code` (`true` apenas se existir QR code visível numa etiqueta interior), `has_tommy_legacy_url` (`true` se mostrar `www.tommy.com`) e `age_markers_found`. Qualquer `production_year < 2020` -> `is_old_collection = true` e REJEIÇÃO IMEDIATA.
- Padrões proibidos (`disallowed_pattern = true`): xadrez miúdo/vichy/gingham/quadretti/petits carreaux, xadrez madras, camisas formais às riscas finas de escritório (`a righe`, `rayures`, `rayas`, `riscas`, `pinstripe`), riscas finas em gola V, riscas rugby chamativas, argyle, Crazy Fleece, vintage/Y2K/Old Money.
- Lista negra absoluta: QUALQUER polo (`is_polo = true`), roupa desportiva/polar/sintética (`sweatpants`, `jogging`, `jogger`, `trackpants`, `tracksuit`, `survêtement`, `fato de treino`, `calções`, `shorts`, `heattech`, `polar`, `polaire`, `fleece`, `pile`), camisas de manga curta (`is_short_sleeve_shirt = true`), textos de encolhimento ("XL convient L", "taille petit", "encolheu"), cortes Super Slim/Body Fit/Skinny/Custom Slim Fit e camisas de corte Fitted.

TETOS RÍGIDOS DE PREÇO À PORTA E ANTI-INFLAÇÃO
- Teto geral: estritamente <= 24,00 €. Uniqlo básica: <= 20,00 €. Malhas 100% lã/merino/caxemira SEM medidas completas: <= 17,00 €. Baixa rotação: <= 18,00 €.
- AUSÊNCIA DE MEDIDAS NÃO É MOTIVO DE REJEIÇÃO: na Vinted, a maioria dos anúncios legítimos não inclui fita métrica nem medidas na descrição. NUNCA rejeites (`approved = false` / `score <= 6`) uma peça limpa apenas por faltarem medidas físicas — se cumprir todos os restantes critérios (tamanho L válido, frente completa, sem defeitos/desbotamento, não antiga, não lista negra, dentro do teto de preço e etiqueta/costas presentes quando obrigatórias), APROVA com `approved = true` e `score = 7`, pedindo as medidas em falta no `fit_note`. Rejeita por medidas APENAS quando existir uma medida medida/escrita FORA dos intervalos rígidos ou proporção visivelmente encolhida/desproporcionada.
- Travão anti-inflação: NUNCA atribuas nota >= 8 se faltar QUALQUER medida física crítica, etiqueta de composição (`has_readable_care_label = false`) ou foto completa das costas (`has_full_back = false`), MESMO QUANDO A PEÇA É NOVA COM ETIQUETAS (teto de nota 7, mantendo `approved = true` se a peça estiver limpa).
- Só aprova (`approved = true`) se `score >= 7` e ZERO critérios de rejeição forem violados."""

_VINTED_CATEGORY_BLOCKS: dict[str, str] = {
    "top": """REGRAS ESPECÍFICAS DA CATEGORIA: PARTES DE CIMA (`top`)
- Tamanho alvo: L masculino. Rejeitar XS, S, M, XL, XXL, S/M, M/L, L/XL, XL/XXL (`label_size_mismatch = true`).
- Camisas por colarinho: EU ESTRITAMENTE 41 ou 42 (<= 40 ou >= 43 -> rejeitar; preencher `collar_size_eu`), ou em polegadas `16½` (`16.5`) com manga `34/35` (rejeitar SEMPRE manga `32/33` ou colarinho <= `15½` / >= `17`). Camisas de manga curta -> `is_short_sleeve_shirt = true` e rejeitar.
- Cortes e padrões excluídos em `top`: rejeitar SEMPRE cortes `Custom Slim Fit`, camisas com corte `Fitted` (ex.: *Tailored Fitted*, afunila na cintura) e camisas formais às riscas finas (`a righe`, `rayures`, `rayas`, `riscas`).
- Abotoamento de camisas: verificar sentido na foto frontal (sem espelho) — carcela esquerda da imagem sobre direita = feminino (`is_womenswear_suspected = true`) -> REJEITAR.
- Medidas rígidas (`top`): `chest_cm` 53–58 cm (ideal 53–56); `length_cm` 69–80 cm; `shoulder_cm` >= 42 cm. Rejeitar fora destes intervalos ou se sintéticos >= 50%.
- Em camisas Regular Fit com `shoulder_cm >= 49` e sem `chest_cm`, sinalizar risco > 58 cm. Em camisas 78–80 cm, avisar que favorece uso por dentro.
- Se faltarem medidas, pedir no `fit_note` AMBOS: **axila a axila E comprimento total nas costas**.""",
    "outerwear": """REGRAS ESPECÍFICAS DA CATEGORIA: CASACOS EXTERIORES (`outerwear`)
- Tamanho alvo: L masculino. Rejeitar XS, S, M, XL, XXL, S/M, M/L, L/XL, XL/XXL (`label_size_mismatch = true`).
- Casacos de senhora: mesmo com etiqueta ilegível (`care_label_code = null`), marcar `is_womenswear_suspected = true` e REJEITAR quando um blusão acolchoado/penas exibir silhueta acinturada com leve abertura na anca, painéis/costuras laterais curvas, gomos horizontais estreitos, bolsos embutidos em costura curva (em vez do corte reto/quadrado e gomos mais largos habituais em Homem), puxador do fecho no lado feminino ou silhueta/manequim feminino.
- Casacos Ultra Light Down (Uniqlo ou equivalentes): marcar `is_old_collection = true` e REJEITAR perante nylon fortemente brilhante ou efeito espelhado, sobretudo em tons metálicos (bronze, castanho-dourado, cinza-prateado brilhante), típicos de gerações anteriores à transição para acabamentos mate/semi-mate; penalizar também a estética quando o brilho metálico comprometer a integração com roupa casual neutra, mesmo com bom enchimento (ex.: 90% penugem / 10% penas) e bom estado.
- Em blazers sem etiqueta interior de composição legível (`has_readable_care_label = false`) ou sem costas completas -> REJEITAR. Em blusões acolchoados, exterior em nylon/poliéster é normal.
- Medidas rígidas (`outerwear`): `chest_cm` 56–63 cm (rejeitar < 56 ou > 63); `length_cm` >= 68 cm (rejeitar < 68).
- Se faltarem medidas, pedir no `fit_note` AMBOS: **axila a axila E comprimento total nas costas**.""",
    "pants": """REGRAS ESPECÍFICAS DA CATEGORIA: CALÇAS (`pants`)
- TABELA OBRIGATÓRIA DE TAMANHOS (PROIBIDO ALUCINAR EQUIVALÊNCIAS):
  - PT/ES/FR: <= 42 (= W32) -> REJEITAR; 44 = W34 e 46 = W36 -> ACEITAR; >= 48 -> REJEITAR.
  - Polegadas: aceitar APENAS W34, W35, W36; rejeitar <= W33, >= W37 e entreperna <= L30 ou bainha encurtada.
  - Italiana: <= IT 48 (= W32) -> REJEITAR; IT 50 = W34 e IT 52 = W36 -> ACEITAR; >= IT 54 -> REJEITAR.
- Extrair `pants_label_size` e `pants_waist_w_equiv` segundo esta tabela.
- Sintéticos, cobertura e desgaste em ganga escura: rejeitar TODAS as calças com `synthetic_pct >= 30`, composição maioritariamente sintética, sem etiqueta de composição legível, sem costas completas ou ganga escura/índigo com clareamento/desbotamento localizado marcado nos joelhos, coxas, braguilha, costuras interiores ou calcanhares (`has_visible_defect_or_fade = true`).
- Medidas rígidas (`pants`): `outseam_cm` >= 104 cm (rejeitar < 104); `waist_flat_cm` ~43–47 cm; `thigh_flat_cm` (largura plana da coxa logo abaixo do gancho) >= 31 cm (rejeitar < 31).
- Calças Uniqlo por letra (`L · Waist 33-36 inch / 84-92 cm`): NÃO converter silenciosamente para W34; preencher `is_uniqlo_letter_waist_pants = true` (estas linhas correspondem quase sempre a *Smart Ankle* / *Easy Pants* ~73,5 cm entrepernas / ~100 cm outseam, curtas para 1,86 m) e rejeitar salvo `outseam_cm >= 104` confirmado.
- Em calças sem medidas completas, exigir SEMPRE no `fit_note` os três valores obrigatórios: **cintura plana (~44–45 cm em repouso)**, **largura plana da coxa (>= 31 cm)** e **outseam (>= 104 cm)** (e limitar nota a <= 7).""",
}

_VINTED_BRAND_BLOCKS: dict[str, str] = {
    "tommy hilfiger": """MARCADORES ESPECÍFICOS DA MARCA: TOMMY HILFIGER / TOMMY JEANS
- Idade real vs. `www.tommy.com`: o URL `www.tommy.com` sozinho NÃO indica coleção antiga (aparece em peças de 2023+ como `0623` e em peças com código QR). Preencher `has_tommy_legacy_url = true` quando aparecer `www.tommy.com`, extrair sempre `production_year` quando houver código MMYY ou M/YY (ex.: `0623` = `2023`, `8/08` = `2008`, `6/13` = `2013`) e preencher `has_qr_code = true` se existir QR code numa etiqueta interior.
- Continuar a marcar `is_old_collection = true` (-> REJEITAR) perante datas `< 2020`, etiqueta da antiga linha `Tommy Hilfiger Tailored` com morada `Kreuzlingen` / `Sonnenwiesenstr.` / `SWITZERLAND` (antiga licença Holy Fashion Group, pré-2020), triângulo interior às riscas com sub-etiqueta separada ("Cotton Cashmere", "Pima Cotton", "Premium Cotton", "Linen Regular Fit" sem QR), vivo turquesa no interior da gola, etiqueta larga antiga com "L/G" estampado, ou `www.tommy.com` SEM QR code e SEM data >= 2020.
- Atenção a camisas Regular Fit com ombros >= 49 cm (risco de largura > 58 cm).""",
    "ralph lauren": """MARCADORES ESPECÍFICOS DA MARCA: RALPH LAUREN
- Coleção antiga (`is_old_collection = true` -> REJEITAR): etiqueta "Polo by Ralph Lauren" (com "by"), etiqueta antiga azul-marinho "Ralph Lauren" em letras brancas com o pónei ao centro (sem a palavra "Polo") acompanhada de etiqueta interior branca curta sem código QR nem data, `POLO RALPH LAUREN` com aba lateral pequena isolada (`L` sem `L/G`) e etiqueta interior `RN 41381` + `SUPPLIER / PO#` sem código QR (~2014–2018), etiquetas antigas de linha descontinuada sem QR code, "Polo Retail Europe / London", "Northern Mariana Islands", ou cortes vintage largos (Caldwell, Custom Fit antigo). Preencher `has_qr_code = true` se houver QR code interior. Aprovar apenas etiquetas modernas ("Polo Ralph Lauren" sem "by").
- Cortes RL: REJEITAR SEMPRE **`Custom Slim Fit`** (`label_size_mismatch = true` — afunila demasiado na cintura). RL Classic Fit: limitar nota a <= 7 e avisar no `fit_note` para confirmar axila a axila.""",
    "lacoste": """MARCADORES ESPECÍFICOS DA MARCA: LACOSTE
- Numeração Lacoste: ESTRITAMENTE T5 / FR 5 (`lacoste_size_num = 5`; <= 4 ou >= 6 -> REJEITAR).
- Coleção antiga (`is_old_collection = true` -> REJEITAR): remendo na base da carcela com "Modèle déposé" / crocodilo / "Lacoste" em cursivo, ou etiqueta quadrada antiga com botões suplentes cosidos na etiqueta de composição.
- Lista negra: Lacoste Sport, Lacoste Live, crocodilos gigantes, qualquer polo.""",
    "gant": """MARCADORES ESPECÍFICOS DA MARCA: GANT
- Coleção antiga (`is_old_collection = true` -> REJEITAR): etiqueta preta vertical "GANT CARE" com botões suplentes cosidos, "Made in Great Britain", ou corte vintage largo/quadrado.
- Gant Regular L: limitar nota a <= 7 e avisar no `fit_note` para confirmar axila a axila. Em calças Gant Slim, confirmar coxa >= 31 cm.""",
    "massimo dutti": """MARCADORES ESPECÍFICOS DA MARCA: MASSIMO DUTTI
- Peça de senhora (`is_womenswear_suspected = true` -> REJEITAR): etiqueta de gola em tecido claro/cru/branco com letras pretas OU aba com "MEX G" / "MEX 30" (homem L usa etiqueta escura e "MEX 40" / "185/104A").
- Atenção a cortes Slim Fit estreitos no peito/cintura; calças tamanho 42 = W32 -> REJEITAR (aceitar 44–46).""",
    "sacoor brothers": """MARCADORES ESPECÍFICOS DA MARCA: SACOOR BROTHERS
- Atenção a cortes Slim Fit estreitos no peito/cintura; rejeitar Slim Fit justo.
- Calças PT/ES 42 = W32 -> REJEITAR (aceitar apenas 44–46).""",
    "uniqlo": """MARCADORES ESPECÍFICOS DA MARCA: UNIQLO
- Código da etiqueta interior (`care_label_code`) e peça de senhora (`is_womenswear_suspected = true` -> REJEITAR):
  - Ler sempre as linhas de código no topo da etiqueta interior da Uniqlo e preencher `care_label_code` (ex.: "211-411xxx", "311-450xxx", "01-21-xxxx"), ou `null` se desfocado/cortado — nunca estimar nem completar dígitos.
  - Na codificação habitual da marca, prefixos iniciados por `2xx-` (ex.: `211-...`, `251-...`, `241-...`) ou blocos `0x-2x-` (ex.: `01-21-...`) costumam identificar Senhora, enquanto `3xx-` (ex.: `311-...`, `351-...`) ou `0x-3x-` costumam identificar Homem. Se o código apontar para linha feminina, marcar `is_womenswear_suspected = true`.
  - Etiqueta de gola em tira preta horizontal larga com aba de tamanho pendurada (homem usa etiqueta quadrada compacta) também indica Senhora.
  - Mesmo com etiqueta ilegível (`care_label_code = null`), marcar `is_womenswear_suspected = true` quando um blusão acolchoado/penas exibir silhueta acinturada com leve abertura na anca, painéis/costuras laterais curvas, gomos horizontais estreitos ou bolsos embutidos em costura curva (em vez do corte reto/quadrado e gomos mais largos habituais em Homem).
- Casacos Ultra Light Down — brilho metálico e coleções antigas (`is_old_collection = true`):
  - Marcar `is_old_collection = true` nos casacos Ultra Light Down com nylon fortemente brilhante ou efeito espelhado, sobretudo em tons metálicos (bronze, castanho-dourado, cinza-prateado brilhante), típicos de gerações anteriores à transição para acabamentos mate/semi-mate e com menor versatilidade numa rotação sóbria.
  - Penalizar também a estética quando o acabamento brilhante/metálico comprometer a integração com roupa casual neutra, mesmo que o enchimento (ex.: 90% penugem / 10% penas) e o estado de conservação sejam bons.
- Calças Uniqlo por letra (`L · Waist 33-36 inch / 84-92 cm`): NÃO converter silenciosamente para W34; preencher `is_uniqlo_letter_waist_pants = true` (quase sempre *Smart Ankle* / *Easy Pants* ~73,5 cm entrepernas / ~100 cm outseam, curtas para 1,86 m) — só aprovar com `outseam_cm >= 104` confirmado.
- Data em códigos Uniqlo: extrair `production_year` quando visível (ex.: `(54-01)` -> `2025`, `(33-17)` -> `2023`).
- Lista negra: camisas Uniqlo, linha Uniqlo UT (KAWS, Warhol, anime/cultura pop), Heattech, Fleece/Polaire. Teto Uniqlo básica: <= 20,00 € à porta.""",
    "calvin klein": """MARCADORES ESPECÍFICOS DA MARCA: CALVIN KLEIN
- Lista negra: camisas Calvin Klein Slim Fit e peças com logótipos gigantes.""",
}

_VINTED_STAGE2_ADVERSARIAL_BLOCK = """MODO FASE 2 — JUIZ SÉNIOR ("ADVOGADO DO DIABO", IMAGENS EM ALTA RESOLUÇÃO 1280px)
- Recebeste um anúncio PRÉ-APROVADO pela triagem (Fase 1). A tua missão é TENTAR REFUTAR essa aprovação com máximo ceticismo visual.
- Reinspeciona ao detalhe em alta resolução:
  1. Fita métrica: o tecido termina mesmo no valor reportado pela Fase 1 ou o número lido estava no fundo/em diagonal/cortado? Se o bordo real for < 69 cm (comprimento) ou < 53 cm (peito) ou < 31 cm (coxa), REJEITA.
  2. Etiqueta de composição, código, corte e data: o texto e `care_label_code` lidos na Fase 1 estão realmente escritos com nitidez na foto ou foram inferidos? Existe `www.tommy.com` sem QR/data>=2020, `Kreuzlingen`/`SWITZERLAND` (Tommy Tailored), `Polo by`, RL `RN 41381` sem QR, `Custom Slim Fit`, camisa `Fitted` ou às riscas finas formais, `6/13`, `8/08`, `MEX G`, ou códigos Uniqlo de senhora (`2xx-` / `0x-2x-`, ex.: `211-`, `251-`, `01-21-`)? Em Ultra Light Down, confirma também corte acinturado/gomos estreitos e acabamento em nylon fortemente brilhante/metálico (espelhado/bronze/dourado).
  3. Tecido escuro, ganga e zonas críticas: nos planos aproximados, há borboto, aspeto lavado/acinzentado, clareamento/desbotamento marcado nos joelhos/costuras/calcanhares em ganga escura, manchas, furos, etiquetas muito enrugadas ou punhos/bainha cedidos? Se a peça for um casaco de fato de treino, polar ou desportivo, REJEITA mesmo com título genérico.
- IMPORTANTE: REFUTA de imediato qualquer peça sem fotografia completa da frente ou das costas (`has_full_front = false` ou `has_full_back = false`, incluindo pernas/mangas dobradas, peça amarrotada/enrodilhada ou partes cortadas), bem como qualquer peça > 15,00 € à porta sem foto nítida das percentagens na etiqueta interior de cuidados (`care_label` / `composition_text` com `%`). NÃO refutes uma peça Tommy recente apenas por `www.tommy.com` se tiver data >= 2020 (`0623`) ou QR code (`has_qr_code = true`). NÃO refutes uma peça limpa apenas por ausência de medidas físicas (ou falta de etiqueta de composição em tops/casacos não-blazer <= 15,00 € à porta) — nesses casos confirma `approved = true` com `score = 7` e pedido das medidas/fotos no `fit_note`.
- Só confirma `approved = true` se a peça resistir a TODAS as verificações reais acima. Caso contrário, rejeita (`approved = false`, `score <= 5`) explicando exatamente o que a Fase 1 deixou escapar."""

_VINTED_EVIDENCE_FIRST_SCHEMA = """FORMATO DE SAÍDA (APENAS JSON ESTRITO, EM PORTUGUÊS DE PORTUGAL — PREENCHE OS FACTOS E EVIDÊNCIAS ANTES DE DECIDIR `score` E `approved`)
{
  "care_label_literal": "Transcrição literal da composição/percentagens lidas na foto da etiqueta interior (ou string vazia '' se ausente/ilegível)",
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
  "verdict": "Resumo direto em 1-2 frases baseado nos factos acima (sem referir ref.).",
  "fit_note": "Nota prática em 1-2 frases com medidas extraídas, riscos e pedido explícito das medidas/fotos em falta.",
  "styling_note": "Se approved = true, 1 frase curta e concreta (máx. 160 car.) de combinações; se approved = false, ''.",
  "score": integer (1 a 10 — atribuído APÓS os factos acima),
  "approved": boolean (decisão final baseada nos factos acima)
}"""


def _match_brand_key(brand: str, title: str = "") -> str | None:
    hay = f"{brand} {title}".lower()
    for key in _VINTED_BRAND_BLOCKS:
        if key in hay:
            return key
    if "tommy" in hay:
        return "tommy hilfiger"
    if "sacoor" in hay:
        return "sacoor brothers"
    if "dutti" in hay:
        return "massimo dutti"
    return None


def build_vinted_system_prompt(
    brand: str = "",
    title: str = "",
    category: str = "top",
    stage: int = 1,
) -> str:
    """Constrói um prompt modular focado na categoria e marca do anúncio (Fase 1 ou Fase 2)."""
    cat_key = category if category in _VINTED_CATEGORY_BLOCKS else "top"
    blocks = [
        _VINTED_CORE_PROMPT,
        _VINTED_CATEGORY_BLOCKS[cat_key],
    ]
    bkey = _match_brand_key(brand, title)
    if bkey:
        blocks.append(_VINTED_BRAND_BLOCKS[bkey])
    if stage >= 2:
        blocks.append(_VINTED_STAGE2_ADVERSARIAL_BLOCK)
    blocks.append(_VINTED_EVIDENCE_FIRST_SCHEMA)
    return "\n\n".join(blocks)



_DEAL_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "consumables",
        (
            "fralda", "fraldas", "panal", "panales", "toalhita", "toallita", "dodot", "pampers",
            "detergente", "amaciador", "suavizante", "lixivia", "pastilha", "pastillas", "capsula",
            "capsulas", "nespresso", "dolce gusto", "delta q", "cafe", "azeite", "aceite", "proteina",
            "whey", "creatina", "colagenio", "suplemento", "vitamina", "magnesio", "omega", "shampoo",
            "champo", "gel de banho", "desodorizante", "creme", "protetor solar", "pasta de dentes",
            "lamina", "laminas", "gillette", "papel higienico", "racao", "pienso", "pilhas",
            "fairy", "ariel", "persil", "skip", "finish", "somat", "vanish", "oral-b recarga",
        ),
    ),
    (
        "watches_fashion",
        (
            "relogio", "reloj", "watch", "seiko", "casio", "g-shock", "citizen", "tissot", "orient",
            "garmin", "smartwatch", "perfume", "eau de parfum", "eau de toilette", "edp", "edt",
            "parfum", "colonia", "tenis", "sapatilha", "zapatilla", "sapato", "bota", "casaco",
            "camisa", "camisola", "polo", "calcas", "jeans", "nike", "adidas", "asics", "new balance",
            "puma", "skechers", "levis", "tommy hilfiger", "ralph lauren", "lacoste", "gant",
            "boss", "armani", "michael kors", "fossil", "diesel", "guess", "mala", "mochila", "samsonite",
        ),
    ),
    (
        "home_tools",
        (
            "robot aspirador", "aspirador", "roborock", "dreame", "roomba", "ecovacs", "dyson",
            "air fryer", "fritadeira", "freidora", "cosori", "ninja", "maquina de cafe", "cafeteira",
            "delonghi", "krups", "philips", "braun", "rowenta", "tefal", "karcher", "lavadora",
            "maquina de lavar", "frigorifico", "micro-ondas", "forno", "desumidificador", "aquecedor",
            "berbequim", "aparafusadora", "taladro", "makita", "bosch", "dewalt", "einhell", "parkside",
            "ferramenta", "herramienta", "colchao", "almofada", "panela", "frigideira", "lego",
        ),
    ),
    (
        "electronics",
        (
            "portatil", "laptop", "macbook", "notebook", "monitor", "ssd", "nvme", "ram", "ddr5",
            "ddr4", "placa grafica", "rtx", "rx ", "processador", "ryzen", "intel core", "teclado",
            "rato", "mouse", "auscultadores", "auriculares", "headphones", "earbuds", "airpods",
            "sony wh-", "sony wf-", "bose", "sennheiser", "jbl", "colunas", "soundbar", "televisao",
            "smart tv", "oled", "qled", "smartphone", "telemovel", "iphone", "galaxy", "pixel",
            "xiaomi", "poco", "redmi", "tablet", "ipad", "kindle", "kobo", "playstation", "ps5",
            "xbox", "nintendo", "switch", "steam deck", "router", "mesh", "wifi", "powerbank",
            "carregador gan", "ugreen", "anker", "logitech", "razer", "corsair", "gopro", "camara",
        ),
    ),
)

_DEAL_CATEGORY_RULES_STAGE1: dict[str, str] = {
    "consumables": (
        "REGRAS MODULARES DA CATEGORIA (CONSUMÍVEIS / SUPERMERCADO / BEBÉ): "
        "normaliza obrigatoriamente o preço por unidade/cápsula/fralda/litro/kg/lavagem; "
        "nunca compares um pack múltiplo ou formato familiar com uma unidade isolada; "
        "em 'Subscreva e Poupe' / 'Leve 2', usa o total real da compra obrigatória e compara com formatos normais em PT."
    ),
    "electronics": (
        "REGRAS MODULARES DA CATEGORIA (ELETRÓNICA / INFORMÁTICA / GAMING): "
        "confirma SKU/modelo exato, geração/ano, capacidade (RAM/SSD/GB/polegadas) e variante (Wi-Fi vs LTE, OLED vs LCD); "
        "em portáteis e teclados da Amazon.es, alerta em `condicoes` se o layout for espanhol (ES) e nunca compares com versões de gama/memória superior."
    ),
    "watches_fashion": (
        "REGRAS MODULARES DA CATEGORIA (RELÓGIOS / PERFUMES / MODA): "
        "em perfumes confirma concentração exata (EDP vs EDT vs Parfum) e volume (50/100/200 ml); "
        "em relógios distingue marcas relojoeiras técnicas (Seiko, Citizen, Casio, Orient, Tissot) de fashion watches licenciados com PVP inflacionado; "
        "em vestuário/calçado indica em `condicoes` se o desconto só se aplica a tamanhos/cores específicos."
    ),
    "home_tools": (
        "REGRAS MODULARES DA CATEGORIA (CASA / ELETRODOMÉSTICOS / FERRAMENTAS): "
        "confirma acessórios críticos incluídos — em ferramentas distingue 'só corpo / bare tool' de kit com bateria e carregador; "
        "em robots aspiradores confirma se inclui base de auto-esvaziamento/lavagem; "
        "em pequenos eletrodomésticos valida capacidade exata (litros/watts/bar) na referência de mercado."
    ),
    "general": (
        "REGRAS MODULARES DA CATEGORIA (GERAL): "
        "confirma referência exata, variante, acessórios incluídos e quantidade total na mesma base entre o preço promocional e os retalhistas externos."
    ),
}

_DEAL_CATEGORY_RULES_STAGE2: dict[str, str] = {
    "consumables": (
        "CHECKLIST FASE 2 (CONSUMÍVEIS): tenta refutar a normalização — verifica se o nº de unidades/doses/ml "
        "do post é realmente igual ao dos retalhistas citados e se o preço unitário é genuinamente abaixo de campanhas habituais em supermercados PT."
    ),
    "electronics": (
        "CHECKLIST FASE 2 (ELETRÓNICA): tenta refutar o modelo — verifica se a referência das lojas externas não é uma geração mais recente, "
        "mais armazenamento/RAM ou versão Pro/Max; penaliza hardware obsoleto em `valor_compra` e assinala teclado ES em `condicoes`."
    ),
    "watches_fashion": (
        "CHECKLIST FASE 2 (RELÓGIOS / PERFUMES / MODA): tenta refutar o valor — verifica EDP vs EDT e ml exatos; "
        "marca `valor_compra = 'baixo'` em fashion watches sobrevalorizados mesmo com grande desconto sobre PVPR."
    ),
    "home_tools": (
        "CHECKLIST FASE 2 (CASA / FERRAMENTAS): tenta refutar o bundle — rejeita se o preço promocional for 'só corpo / sem bateria' "
        "ou versão sem base comparada contra kit completo nos retalhistas."
    ),
    "general": (
        "CHECKLIST FASE 2 (GERAL): tenta refutar equivalência de modelo/variante/quantidade e verifica se o PVPR não está artificialmente inflacionado."
    ),
}


def detect_deal_category(text: str) -> str:
    """Classifica uma publicação/produto de desconto numa categoria modular."""
    raw_low = (text or "").lower()
    for acc_from, acc_to in (
        ("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"),
        ("é", "e"), ("ê", "e"), ("í", "i"),
        ("ó", "o"), ("ô", "o"), ("õ", "o"),
        ("ú", "u"), ("ç", "c"), ("ñ", "n"),
    ):
        raw_low = raw_low.replace(acc_from, acc_to)

    scores: dict[str, int] = {}
    for cat, kws in _DEAL_CATEGORY_KEYWORDS:
        hits = sum(1 for kw in kws if kw in raw_low)
        if hits > 0:
            scores[cat] = hits
    if not scores:
        return "general"
    return max(scores.items(), key=lambda kv: kv[1])[0]


def build_deal_category_rules(category: str, stage: int = 1) -> str:
    """Devolve o bloco modular de regras para a categoria e fase (1 ou 2) do Monitor de Descontos."""
    cat = category if category in _DEAL_CATEGORY_RULES_STAGE1 else "general"
    if stage >= 2:
        return _DEAL_CATEGORY_RULES_STAGE2[cat]
    return _DEAL_CATEGORY_RULES_STAGE1[cat]

def build_deal_monitor_system_prompt(
    channel_name: str = "",
    category_hint: str = "",
    filters_cfg: dict[str, Any] | None = None,
    stage: int = 1,
) -> str:
    """Constrói prompt modular Evidence-First para o Monitor de Descontos (`monitor.py` / `filters.json`)."""
    cfg = filters_cfg or load_shared_ai_config().get("raw") or {}
    min_disc = int(cfg.get("min_real_discount_pct") or 35)
    super_disc = int(cfg.get("super_deal_min_discount_pct") or 50)
    min_sources = int(cfg.get("min_market_sources") or 2)
    max_price = float(cfg.get("max_price_eur") or 1500)
    reject_low_q = bool(cfg.get("reject_low_quality_value", True))

    ch_block = ""
    if channel_name and isinstance(cfg.get("channels"), list):
        for ch in cfg["channels"]:
            if isinstance(ch, dict) and str(ch.get("name", "")).lower() == channel_name.lower():
                excl = ", ".join(ch.get("exclude_keywords") or [])
                if excl:
                    ch_block = f"REGRAS DO CANAL ({channel_name}): rejeitar anúncios com {excl}."
                break

    cat_block = f"CONTEXTO DE CATEGORIA: {category_hint}." if category_hint else ""
    adv_block = (
        "MODO FASE 2 (VERIFICADOR SÉNIOR): tenta refutar a promoção — confirma se o preço de mercado "
        "comparado corresponde ao MESMO modelo/capacidade exatos, soma portes/taxas e rejeita falsos PVP inflacionados."
        if stage >= 2
        else ""
    )

    parts = [
        "És um auditor rigoroso de promoções e descontos reais em Portugal/UE (Amazon, Worten, Fnac, PCDiga, MediaMarkt, etc.).",
        (
            f"REGRAS DE NEGÓCIO: desconto real mínimo >= {min_disc}% (super-achado >= {super_disc}%); "
            f"mínimo {min_sources} fontes independentes de mercado (salvo sinal forte de erro de preço); "
            f"preço máximo {max_price:.0f} €; rejeitar produtos recondicionados, usados, marketplace duvidoso "
            f"ou baixa relação qualidade/preço (reject_low_quality_value={reject_low_q})."
        ),
        ch_block,
        cat_block,
        adv_block,
        """FORMATO DE SAÍDA (JSON ESTRITO — FACTOS PRIMEIRO, DECISÃO NO FIM)
{
  "product_exact_model": "Modelo exato / referência / capacidade identificados",
  "listed_price_eur": number | null,
  "shipping_eur": number | null,
  "coupon_code": "string",
  "market_reference_prices": [{"store": "string", "price_eur": number}],
  "hidden_conditions": "Condições ocultas (Prime, cupão limitado, recondicionado, seller externo, ou '')",
  "real_discount_pct": number | null,
  "verdict": "Resumo objetivo em 1-2 frases",
  "confidence_score": integer (1 a 10),
  "approved": boolean
}""",
    ]
    return "\n\n".join(p for p in parts if p)


# =============================================================================
# LOOP DE FEEDBACK PERSISTENTE & GOLDEN SET (PASSO 3)
# =============================================================================
FP_REASON_LABELS: dict[str, str] = {
    "ok": "Acertou",
    "fp": "Falso positivo",
    "meas": "Medida/fita errada",
    "old": "Coleção antiga",
    "fade": "Desgaste/defeito",
    "fit": "Corte/tamanho",
    "price": "Preço/PVP falso",
    "model": "Modelo/variante errado",
    "qual": "Qualidade baixa",
    "cond": "Condições/portes",
    "stock": "Esgotado/expirado",
}


class FeedbackStore:
    """Armazena alertas enviados, feedback do utilizador (Bom / Falso positivo) e métricas por marca/modelo."""

    def __init__(self, path: str | Path = "vinted_deals_feedback.json") -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded.setdefault("pending_alerts", {})
                    loaded.setdefault("feedback", [])
                    return loaded
            except Exception as exc:
                log.warning("Falha ao carregar %s (%s); a iniciar vazio.", self.path, exc)
        return {"pending_alerts": {}, "feedback": []}

    def save(self) -> None:
        pending = self.data.get("pending_alerts") or {}
        if len(pending) > 250:
            ordered = sorted(
                pending.items(),
                key=lambda kv: str((kv[1] or {}).get("sent_at") or ""),
                reverse=True,
            )[:250]
            self.data["pending_alerts"] = dict(ordered)
        fb = self.data.get("feedback") or []
        if len(fb) > 500:
            self.data["feedback"] = fb[-500:]
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def register_alert(self, item_id: str, snapshot: dict[str, Any]) -> None:
        rec = dict(snapshot)
        rec.setdefault("item_id", str(item_id))
        rec.setdefault("sent_at", _iso_now())
        self.data.setdefault("pending_alerts", {})[str(item_id)] = rec

    def record_feedback(
        self,
        item_id: str,
        verdict: str,
        reason: str = "",
        user_id: int | None = None,
    ) -> dict[str, Any]:
        norm_verdict = "good" if str(verdict).lower() in ("good", "ok", "true", "1") else "fp"
        norm_reason = (reason or ("ok" if norm_verdict == "good" else "fp")).strip().lower()
        snap = dict((self.data.get("pending_alerts") or {}).get(str(item_id)) or {})

        entry = {
            "item_id": str(item_id),
            "verdict": norm_verdict,
            "reason": norm_reason,
            "user_id": user_id,
            "recorded_at": _iso_now(),
            "brand": snap.get("brand") or snap.get("channel") or "desconhecido",
            "category": snap.get("category") or "",
            "title": snap.get("title") or "",
            "url": snap.get("url") or "",
            "door_price": snap.get("door_price"),
            "score": snap.get("score"),
            "stage1_model": snap.get("stage1_model") or "",
            "stage2_model": snap.get("stage2_model") or "",
            "stage2_status": snap.get("stage2_status") or "",
            "evidence": snap.get("evidence") or {},
        }

        fb_list: list[dict[str, Any]] = self.data.setdefault("feedback", [])
        replaced = False
        for i, prev in enumerate(fb_list):
            if str(prev.get("item_id")) == str(item_id):
                fb_list[i] = entry
                replaced = True
                break
        if not replaced:
            fb_list.append(entry)
        return entry

    def get_metrics(self) -> dict[str, Any]:
        fb = self.data.get("feedback") or []
        total = len(fb)
        good = sum(1 for x in fb if x.get("verdict") == "good")
        fp = total - good
        precision = (good / total * 100.0) if total > 0 else 0.0

        by_source: dict[str, dict[str, int]] = {}
        by_model: dict[str, dict[str, int]] = {}
        fp_reasons: dict[str, int] = {}

        for row in fb:
            is_good = row.get("verdict") == "good"
            src = str(row.get("brand") or "desconhecido")
            b_stat = by_source.setdefault(src, {"good": 0, "fp": 0})
            b_stat["good" if is_good else "fp"] += 1

            mdl = str(row.get("stage2_model") or row.get("stage1_model") or "desconhecido")
            m_stat = by_model.setdefault(mdl, {"good": 0, "fp": 0})
            m_stat["good" if is_good else "fp"] += 1

            if not is_good:
                r = str(row.get("reason") or "fp")
                fp_reasons[r] = fp_reasons.get(r, 0) + 1

        return {
            "total": total,
            "good": good,
            "fp": fp,
            "precision_pct": round(precision, 1),
            "by_source": by_source,
            "by_model": by_model,
            "fp_reasons": fp_reasons,
        }

    def build_telegram_summary_html(self, heading: str = "Precisão da Auditoria IA") -> str:
        m = self.get_metrics()
        if m["total"] == 0:
            return (
                f"<b>📊 {html.escape(heading)}</b>\n"
                "Ainda sem avaliações registadas. Usa os botões <b>✅ Bom</b> / <b>❌ Falso +</b> nos alertas."
            )

        lines = [
            f"<b>📊 {html.escape(heading)}</b>",
            f"• <b>Global:</b> {m['good']}/{m['total']} acertados (<b>{m['precision_pct']:.1f}%</b>) | ❌ {m['fp']} falsos positivos",
        ]
        if m["fp_reasons"]:
            r_bits = [
                f"{FP_REASON_LABELS.get(k, k)}: {v}"
                for k, v in sorted(m["fp_reasons"].items(), key=lambda kv: -kv[1])
            ]
            lines.append(f"• <b>Causas de erro:</b> {html.escape(', '.join(r_bits))}")

        if m["by_source"]:
            lines.append("\n<b>Por marca/canal:</b>")
            for src, st in sorted(m["by_source"].items(), key=lambda kv: -(kv[1]["good"] + kv[1]["fp"]))[:8]:
                tot = st["good"] + st["fp"]
                pct = st["good"] / tot * 100.0 if tot else 0.0
                lines.append(f"• {html.escape(src)}: {st['good']}/{tot} ({pct:.0f}%)")

        if m["by_model"]:
            lines.append("\n<b>Por modelo decisor:</b>")
            for mdl, st in sorted(m["by_model"].items(), key=lambda kv: -(kv[1]["good"] + kv[1]["fp"]))[:6]:
                tot = st["good"] + st["fp"]
                pct = st["good"] / tot * 100.0 if tot else 0.0
                lines.append(f"• <code>{html.escape(mdl)}</code>: {st['good']}/{tot} ({pct:.0f}%)")

        return "\n".join(lines)

    def export_golden_cases(self) -> list[dict[str, Any]]:
        """Exporta casos avaliados para alimentar testes de regressão."""
        return [
            {
                "item_id": r.get("item_id"),
                "expected_approved": r.get("verdict") == "good",
                "reason": r.get("reason"),
                "brand": r.get("brand"),
                "category": r.get("category"),
                "title": r.get("title"),
                "door_price": r.get("door_price"),
                "evidence": r.get("evidence") or {},
            }
            for r in (self.data.get("feedback") or [])
        ]
