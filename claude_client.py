"""JARVIS · Anthropic SDK wrapper.

Centralizza chiamate a Claude API con:
  - Lazy client init (evita di rompere i test se ANTHROPIC_API_KEY manca)
  - Prompt caching automatico sul system prompt (per ridurre costi su chiamate
    ripetute con lo stesso preambolo)
  - Structured outputs via output_config.format → JSON parsato e validato
  - Decision logging in jarvis_decisions/<timestamp>_<flow>.json per
    riproducibilita' della tesi

Default model: claude-opus-4-7 (configurabile via env JARVIS_MODEL_DEFAULT).
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import anthropic

logger = logging.getLogger("jarvis.claude")

DEFAULT_MODEL = os.environ.get("JARVIS_MODEL_DEFAULT", "claude-opus-4-7")
FAST_MODEL = os.environ.get("JARVIS_MODEL_FAST", "claude-haiku-4-5")
DECISION_DIR = Path(__file__).resolve().parent / "jarvis_decisions"

_client: Optional[anthropic.Anthropic] = None


def get_client() -> anthropic.Anthropic:
    """Lazy init. Raise RuntimeError chiaro se la API key manca."""
    global _client
    if _client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY non impostata. Imposta la variabile d'ambiente "
                "prima di usare l'orchestrator JARVIS."
            )
        _client = anthropic.Anthropic(api_key=api_key)
        logger.info(f"Anthropic client inizializzato (default model={DEFAULT_MODEL})")
    return _client


class ClaudeCallError(Exception):
    """Errore azionabile sollevato da call_structured con dettagli typed."""
    def __init__(self, kind: str, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.kind = kind          # "auth" | "rate_limit" | "bad_request" | "server" | "network" | "schema"
        self.message = message
        self.status_code = status_code


def _safe_create(client: anthropic.Anthropic, **kwargs):
    """Wrapper su client.messages.create che traduce eccezioni Anthropic in
    ClaudeCallError azionabili. SDK già auto-retry su 429/5xx (max_retries=2)."""
    try:
        return client.messages.create(**kwargs)
    except anthropic.AuthenticationError as e:
        raise ClaudeCallError(
            "auth",
            "API key non valida o scaduta. Verifica ANTHROPIC_API_KEY.",
            getattr(e, "status_code", 401),
        ) from e
    except anthropic.PermissionDeniedError as e:
        raise ClaudeCallError(
            "auth",
            "API key senza permessi per il modello richiesto.",
            getattr(e, "status_code", 403),
        ) from e
    except anthropic.NotFoundError as e:
        raise ClaudeCallError(
            "bad_request",
            f"Modello non trovato (typo nell'ID?): {e.message}",
            getattr(e, "status_code", 404),
        ) from e
    except anthropic.BadRequestError as e:
        raise ClaudeCallError(
            "bad_request",
            f"Richiesta malformata: {e.message}",
            getattr(e, "status_code", 400),
        ) from e
    except anthropic.RateLimitError as e:
        raise ClaudeCallError(
            "rate_limit",
            "Rate limit raggiunto. Aspetta qualche secondo e riprova.",
            getattr(e, "status_code", 429),
        ) from e
    except anthropic.APIStatusError as e:
        if e.status_code >= 500:
            raise ClaudeCallError(
                "server",
                "Servizio Claude temporaneamente non disponibile.",
                e.status_code,
            ) from e
        raise ClaudeCallError(
            "bad_request",
            f"Errore API ({e.status_code}): {e.message}",
            e.status_code,
        ) from e
    except anthropic.APIConnectionError as e:
        raise ClaudeCallError(
            "network",
            f"Errore di rete verso Claude: {e}",
        ) from e


def call_structured(
    *,
    system: str,
    user_message: str,
    schema: dict,
    flow: str,
    input_summary: Optional[dict] = None,
    model: Optional[str] = None,
    max_tokens: int = 4096,
) -> dict:
    """Chiamata strutturata: forza Claude a rispondere con JSON conforme a `schema`.

    - Prompt caching ephemeral sul blocco system (system + schema concatenati per
      garantire >1024 tok minimi richiesti da Anthropic per attivare la cache).
    - Typed exception handling: ClaudeCallError con .kind azionabile.
    - Retry-on-bad-JSON: se la prima risposta non parsa come JSON valido,
      ritenta UNA volta con un re-prompt esplicito.
    - Loggia richiesta+risposta+usage in jarvis_decisions/<timestamp>_<flow>.json

    Raises:
        ClaudeCallError con .kind in {"auth","rate_limit","bad_request",
        "server","network","schema"} e .message azionabile.

    Returns:
        {parsed, text, usage, elapsed_ms, log_path, stop_reason, retried}
    """
    used_model = model or DEFAULT_MODEL
    client = get_client()

    # Prompt caching: il system prompt + schema sono STATICI per flow.
    # Anthropic richiede min ~1024 tok per attivare la cache (Opus/Sonnet 4.x);
    # includere lo schema nel blocco garantisce di superare la soglia anche per
    # flow con system corto (es. codex, ~580 tok da solo).
    cached_system_text = (
        system
        + "\n\n=== JSON output schema (rispondi conformemente) ===\n"
        + json.dumps(schema, ensure_ascii=False, indent=2)
    )
    system_blocks = [
        {
            "type": "text",
            "text": cached_system_text,
            "cache_control": {"type": "ephemeral"},
        }
    ]

    base_kwargs: dict[str, Any] = {
        "model": used_model,
        "max_tokens": max_tokens,
        "system": system_blocks,
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }

    t_start = time.time()
    response = _safe_create(
        client,
        messages=[{"role": "user", "content": user_message}],
        **base_kwargs,
    )
    elapsed_ms = int((time.time() - t_start) * 1000)

    text = next((b.text for b in response.content if b.type == "text"), "")
    parsed: Optional[dict] = None
    retried = False
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError) as e:
        # Retry-on-bad-JSON: ricostruiamo la stessa request con un follow-up
        # esplicito che chiede di re-emettere SOLO il JSON valido.
        logger.warning(
            f"Prima risposta non parsabile ({e}); retry con re-prompt"
        )
        retried = True
        retry_messages = [
            {"role": "user", "content": user_message},
            {"role": "assistant", "content": text or "(empty)"},
            {"role": "user", "content":
             "La tua risposta precedente non era JSON valido. Re-emetti SOLO "
             "il JSON conforme allo schema, niente prosa, niente markdown, "
             "nessun preambolo. Inizia direttamente con `{` e termina con `}`."},
        ]
        try:
            response = _safe_create(client, messages=retry_messages, **base_kwargs)
            elapsed_ms = int((time.time() - t_start) * 1000)
            text = next((b.text for b in response.content if b.type == "text"), "")
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError) as e2:
            logger.error(f"Anche il retry ha fallito: {e2}; raw={text[:200]!r}")
            parsed = None

    usage = {
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
    }

    # Decision log: scrive un JSON per ogni interazione con Claude per la tesi.
    DECISION_DIR.mkdir(exist_ok=True)
    timestamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    log_entry = {
        "timestamp": timestamp,
        "flow": flow,
        "model": used_model,
        "input_summary": input_summary or {},
        "system": system,
        "user_message": user_message,
        "schema": schema,
        "response_text": text,
        "parsed": parsed,
        "usage": usage,
        "elapsed_ms": elapsed_ms,
        "stop_reason": response.stop_reason,
    }
    log_path = DECISION_DIR / f"{timestamp}_{flow}.json"
    try:
        log_path.write_text(
            json.dumps(log_entry, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as e:
        logger.warning(f"Impossibile scrivere decision log {log_path}: {e}")
        log_path = None  # type: ignore

    logger.info(
        f"Claude {used_model} flow={flow} "
        f"tokens(in={usage['input_tokens']},out={usage['output_tokens']},"
        f"cache_r={usage['cache_read_input_tokens']},cache_w={usage['cache_creation_input_tokens']}) "
        f"elapsed={elapsed_ms}ms"
    )

    return {
        "parsed": parsed,
        "text": text,
        "usage": usage,
        "elapsed_ms": elapsed_ms,
        "log_path": str(log_path) if log_path else "",
        "stop_reason": response.stop_reason,
        "retried": retried,
    }
