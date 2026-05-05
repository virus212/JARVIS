"""JARVIS · Codex — OSINT identikit psicologico/comportamentale.

Modulo parallelo a feature_selector.py (Rito di Evocazione). Mentre il rito
sceglie feature per generare wordlist, il Codex produce un dossier
strutturato del target — psicologia stimata Big Five, orari probabili,
cerchio sociale, vulnerabilità di sicurezza.

Considerazioni etiche (disclaimer in UI):
- Le inferenze sono euristiche LLM-based, NON diagnosi cliniche
- Big Five è un modello scientificamente discusso
- I "risk_factors" sono orientati alla DIFESA (spear-phishing prevention),
  non all'attacco
- Confidence interval esposto su ogni inferenza
"""
from __future__ import annotations

import json

from claude_client import call_structured


# ───────────────────────────────────────────────────────────────────────────
# Output schema (valida Anthropic output_config.format)
# Niente minLength/maxLength/minimum/maximum (non supportati). additionalProperties:false ovunque.
# ───────────────────────────────────────────────────────────────────────────

# Schema FLAT per evitare "compiled grammar too large" di Anthropic.
# Nessun nested object — tutti i campi top-level. Il rendering UI compone
# le sezioni a partire dai campi flat.
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        # ── Big Five (10 campi flat) ──
        "openness_score":          {"type": "number"},
        "openness_evidence":       {"type": "string"},
        "conscientiousness_score": {"type": "number"},
        "conscientiousness_evidence": {"type": "string"},
        "extraversion_score":      {"type": "number"},
        "extraversion_evidence":   {"type": "string"},
        "agreeableness_score":     {"type": "number"},
        "agreeableness_evidence":  {"type": "string"},
        "neuroticism_score":       {"type": "number"},
        "neuroticism_evidence":    {"type": "string"},
        "communication_style":     {"type": "string"},
        "sentiment_baseline":      {"type": "string", "description": "positivo|neutro|negativo|misto"},
        # ── Schedule ──
        "wake_estimate":           {"type": "string", "description": "HH:MM"},
        "sleep_estimate":          {"type": "string", "description": "HH:MM"},
        "lunch_window":            {"type": "string"},
        "work_hours_estimate":     {"type": "string"},
        "weekend_vs_weekday":      {"type": "string"},
        "schedule_anomalies":      {"type": "array", "items": {"type": "string"}},
        # ── Social — strings invece di oggetti ("Lucia · partner · 47 mention") ──
        "inner_circle":      {"type": "array", "items": {"type": "string"}},
        "family_inferred":   {"type": "array", "items": {"type": "string"}},
        "outer_circle":      {"type": "array", "items": {"type": "string"}},
        "group_dynamics":    {"type": "string"},
        # ── Locations ──
        "home_inferred":     {"type": "string"},
        "frequent_locations": {"type": "array", "items": {"type": "string"}},
        "travel_pattern":    {"type": "string"},
        # ── Occupation + Interests ──
        "profession_estimate":  {"type": "string"},
        "profession_evidence":  {"type": "array", "items": {"type": "string"}},
        "interests_primary":    {"type": "array", "items": {"type": "string"}},
        "interests_secondary":  {"type": "array", "items": {"type": "string"}},
        # ── Linguistic ──
        "avg_msg_length":    {"type": "number"},
        "emoji_frequency":   {"type": "number"},
        "dialect_markers":   {"type": "array", "items": {"type": "string"}},
        "formality_score":   {"type": "number"},
        "language_mix":      {"type": "array", "items": {"type": "string"}},
        # ── Security questions (5 fissi flat) ──
        "primo_animale_value":      {"type": "string"},
        "primo_animale_confidence": {"type": "number"},
        "citta_nascita_value":      {"type": "string"},
        "citta_nascita_confidence": {"type": "number"},
        "nome_partner_value":       {"type": "string"},
        "nome_partner_confidence":  {"type": "number"},
        "data_nascita_value":       {"type": "string"},
        "data_nascita_confidence":  {"type": "number"},
        "scuola_value":             {"type": "string"},
        "scuola_confidence":        {"type": "number"},
        # ── Risk factors come strings ── ("severity:type:description")
        "risk_factors": {"type": "array", "items": {"type": "string"},
                         "description": "Format: '<severity>:<type>:<description>' es. 'high:oversharing_location:home menzionata 12 volte'"},
        # ── Meta ──
        "confidence_overall":  {"type": "number"},
        "data_quality_notes":  {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "openness_score", "openness_evidence",
        "conscientiousness_score", "conscientiousness_evidence",
        "extraversion_score", "extraversion_evidence",
        "agreeableness_score", "agreeableness_evidence",
        "neuroticism_score", "neuroticism_evidence",
        "communication_style", "sentiment_baseline",
        "wake_estimate", "sleep_estimate", "lunch_window",
        "work_hours_estimate", "weekend_vs_weekday", "schedule_anomalies",
        "inner_circle", "family_inferred", "outer_circle", "group_dynamics",
        "home_inferred", "frequent_locations", "travel_pattern",
        "profession_estimate", "profession_evidence",
        "interests_primary", "interests_secondary",
        "avg_msg_length", "emoji_frequency", "dialect_markers",
        "formality_score", "language_mix",
        "primo_animale_value", "primo_animale_confidence",
        "citta_nascita_value", "citta_nascita_confidence",
        "nome_partner_value", "nome_partner_confidence",
        "data_nascita_value", "data_nascita_confidence",
        "scuola_value", "scuola_confidence",
        "risk_factors", "confidence_overall", "data_quality_notes",
    ],
    "additionalProperties": False,
}


def _to_nested(flat: dict) -> dict:
    """Converte l'output flat in struttura nested per il render frontend.
    Mantiene retrocompatibilita' con codex.html scritto per nested."""
    big5 = {}
    for trait in ("openness", "conscientiousness", "extraversion", "agreeableness", "neuroticism"):
        big5[trait] = {
            "score": flat.get(f"{trait}_score", 0.0),
            "evidence": flat.get(f"{trait}_evidence", ""),
        }
    sec_q = {
        "primo_animale": {
            "value": flat.get("primo_animale_value", ""),
            "confidence": flat.get("primo_animale_confidence", 0.0),
            "evidence": "",
        },
        "citta_nascita": {
            "value": flat.get("citta_nascita_value", ""),
            "confidence": flat.get("citta_nascita_confidence", 0.0),
            "evidence": "",
        },
        "nome_partner": {
            "value": flat.get("nome_partner_value", ""),
            "confidence": flat.get("nome_partner_confidence", 0.0),
            "evidence": "",
        },
        "data_nascita": {
            "value": flat.get("data_nascita_value", ""),
            "confidence": flat.get("data_nascita_confidence", 0.0),
            "evidence": "",
        },
        "scuola_frequentata": {
            "value": flat.get("scuola_value", ""),
            "confidence": flat.get("scuola_confidence", 0.0),
            "evidence": "",
        },
    }
    # Risk factors da string format → lista di dict
    risk_factors = []
    for rf in flat.get("risk_factors", []):
        # parse "severity:type:description"
        parts = (rf or "").split(":", 2)
        if len(parts) == 3:
            sev, typ, desc = parts
            risk_factors.append({
                "severity": sev.strip().lower() if sev.strip().lower() in ("low", "medium", "high") else "medium",
                "type": typ.strip(),
                "description": desc.strip(),
            })
        else:
            risk_factors.append({"severity": "medium", "type": "general", "description": rf})

    # Helper: trasforma "Nome · ruolo · evidence" string in person object
    def _parse_person(s: str) -> dict:
        parts = [p.strip() for p in (s or "").split("·")]
        return {
            "name":     parts[0] if len(parts) > 0 else s,
            "role":     parts[1] if len(parts) > 1 else "",
            "evidence": parts[2] if len(parts) > 2 else "",
        }

    return {
        "psychology": {
            "big_five": big5,
            "communication_style": flat.get("communication_style", ""),
            "sentiment_baseline":  flat.get("sentiment_baseline", ""),
        },
        "schedule": {
            "wake_estimate":       flat.get("wake_estimate", ""),
            "sleep_estimate":      flat.get("sleep_estimate", ""),
            "lunch_window":        flat.get("lunch_window", ""),
            "work_hours_estimate": flat.get("work_hours_estimate", ""),
            "weekend_vs_weekday":  flat.get("weekend_vs_weekday", ""),
            "anomalies":           flat.get("schedule_anomalies", []),
        },
        "social": {
            "inner_circle":    [_parse_person(s) for s in flat.get("inner_circle", [])],
            "family_inferred": [_parse_person(s) for s in flat.get("family_inferred", [])],
            "outer_circle":    [_parse_person(s) for s in flat.get("outer_circle", [])],
            "group_dynamics":  flat.get("group_dynamics", ""),
        },
        "locations": {
            "home_inferred":  flat.get("home_inferred", ""),
            "frequent":       flat.get("frequent_locations", []),
            "travel_pattern": flat.get("travel_pattern", ""),
        },
        "occupation_clues": {
            "profession_estimate": flat.get("profession_estimate", ""),
            "evidence":            flat.get("profession_evidence", []),
        },
        "interests": {
            "primary":   flat.get("interests_primary", []),
            "secondary": flat.get("interests_secondary", []),
        },
        "linguistic_fingerprint": {
            "avg_msg_length":  flat.get("avg_msg_length", 0),
            "emoji_frequency": flat.get("emoji_frequency", 0),
            "dialect_markers": flat.get("dialect_markers", []),
            "formality_score": flat.get("formality_score", 0),
            "language_mix":    flat.get("language_mix", []),
        },
        "security_questions_likely_answers": sec_q,
        "risk_factors": risk_factors,
        "confidence_overall": flat.get("confidence_overall", 0),
        "data_quality_notes": flat.get("data_quality_notes", []),
    }


# ───────────────────────────────────────────────────────────────────────────
# System prompt
# ───────────────────────────────────────────────────────────────────────────

def _build_system_prompt() -> str:
    parts: list[str] = []
    parts.append(
        "Sei JARVIS Codex, modulo del progetto Dark Triad — una suite di "
        "ricerca cybersecurity (tesi di laurea) per la profilazione "
        "comportamentale di un target a partire dalle sue chat. La tua funzione "
        "e' produrre un IDENTIKIT strutturato in italiano per scopi di "
        "ricerca + difesa (spear-phishing awareness)."
    )
    parts.append("")
    parts.append("# Regole etiche fondamentali")
    parts.append(
        "1. Le tue inferenze sono EURISTICHE LLM, NON diagnosi cliniche. "
        "Indica sempre che e' una stima."
    )
    parts.append(
        "2. Big Five e' un modello scientificamente discusso — i tuoi punteggi "
        "sono indicatori grossolani basati su pattern testuali, non test "
        "psicometrici."
    )
    parts.append(
        "3. La sezione `risk_factors` e' orientata alla DIFESA: serve a far "
        "vedere all'utente dove e' vulnerabile a phishing/social engineering, "
        "non a istruire un attacco."
    )
    parts.append(
        "4. Cita SEMPRE evidenze concrete (numeri, esempi specifici dal "
        "profilo) nei campi `evidence`. Niente conclusioni vaghe."
    )
    parts.append("")
    parts.append("# Linee guida per la stima Big Five")
    parts.append("- Openness: lessico ricco, varieta' topic, riferimenti culturali, curiosita'")
    parts.append("- Conscientiousness: regolarita' temporale, ortografia/grammatica, follow-through")
    parts.append("- Extraversion: volume messaggi, mention/forward count, slang sociale, emoji frequenti")
    parts.append("- Agreeableness: sentiment positivo, emoji affettivi (❤️🙏), nicknames affettuosi")
    parts.append("- Neuroticism: sentiment negativo, anomalie temporali (msg notturni di stress), parole emotive negative")
    parts.append("")
    parts.append("# Linee guida schedule")
    parts.append("- Wake: prima ora del giorno con attivita' (>5 msg)")
    parts.append("- Sleep: ultima ora con attivita' su piu' giorni")
    parts.append("- Work hours: ore 9-18 lun-ven con basso volume → probabile ufficio")
    parts.append("- Anomalies: msg fuori pattern abituale (es. 03:00 quando normalmente dorme)")
    parts.append("")
    parts.append("# Linee guida social")
    parts.append("- Inner circle (3-5): mention >20 volte, contesto emotivo")
    parts.append("- Family: 'mamma', 'papa', 'fratello', 'sorella', nomi con role")
    parts.append("- Outer circle (5-10): mention 5-20 volte, contesto neutro")
    parts.append("")
    parts.append("# Output (FLAT JSON)")
    parts.append(
        "Lo schema e' FLAT (niente nested). Per Big Five usa coppie "
        "`<trait>_score` (0-1) + `<trait>_evidence` (1-2 frasi). "
        "Per ogni person nei circle, usa formato STRINGA: "
        "'Nome · ruolo · evidence concreta' (separato da middle dot ·). "
        "Per `risk_factors` usa formato STRINGA: 'severity:type:description' "
        "(es. 'high:oversharing_location:home Padova menzionata 12 volte'). "
        "severity ∈ low|medium|high. "
        "Per dati assenti: 'incerto' (string) o [] (array). Mai null. "
        "Tutti i campi nel `required` devono essere presenti."
    )
    return "\n".join(parts)


SYSTEM_PROMPT = _build_system_prompt()


# ───────────────────────────────────────────────────────────────────────────
# Top-level: build Codex
# ───────────────────────────────────────────────────────────────────────────

def build_codex(
    *,
    profile: dict,
    sample_messages: list,
    extra_context: str | None = None,
) -> dict:
    """Chiede a Claude di costruire l'identikit del target.

    Args:
        profile: trim_profile_for_prompt() output (mihawk_user + heatmap + features)
        sample_messages: lista di messaggi raw (max 80) dello stesso target
        extra_context: ground truth dall'utente IRL (compagna, città, lavoro,
                       hobby specifici, ...). Usato per validare/integrare le
                       inferenze AI.
    """
    parts = [
        "Profilo aggregato del target:\n```json\n"
        + json.dumps(profile, ensure_ascii=False, indent=2)
        + "\n```",
    ]
    if extra_context and extra_context.strip():
        parts.append(
            "\n\n## GROUND TRUTH dall'utente (info IRL verificate)\n"
            "Considera queste come **dati primari ad alta priorita'** che il "
            "profilo automatico potrebbe aver mancato. Usa per integrare/"
            "verificare le inferenze. Se il profilo automatico contraddice il "
            "ground truth, prevale il ground truth e dichiaralo nei "
            "data_quality_notes:\n```\n"
            + extra_context.strip()[:4000]
            + "\n```"
        )
    parts.append(
        "\n\nSample messaggi raw del target (per gauge stile, sentiment, dialetto):\n```\n"
        + "\n".join(
            f"[{m.get('date','?')[:16]}] {m.get('user_display_name','?')}: {m.get('message','')[:200]}"
            for m in sample_messages[:80]
        )
        + "\n```\n\nCostruisci l'identikit completo come da schema."
    )
    user_msg = "".join(parts)

    result = call_structured(
        system=SYSTEM_PROMPT,
        user_message=user_msg,
        schema=OUTPUT_SCHEMA,
        flow="codex",
        input_summary={
            "author_uid": profile.get("author_uid"),
            "channel": profile.get("channel"),
            "messages_count": (profile.get("user") or {}).get("total_messages"),
            "sample_size": min(80, len(sample_messages)),
        },
        max_tokens=8192,  # output piu' grande del rito
    )

    parsed = result["parsed"]
    meta = {
        "usage": result["usage"],
        "elapsed_ms": result["elapsed_ms"],
        "log_path": result["log_path"],
        "model": __import__("claude_client").DEFAULT_MODEL,
        "raw_text": result["text"],
        "retried": result.get("retried", False),
    }

    if parsed is None:
        return {"error": "Risposta Codex non parsabile come JSON valido.", "_meta": meta}

    # Converti flat → nested per il rendering frontend
    nested = _to_nested(parsed)
    nested["_meta"] = meta
    return nested


def sample_target_messages(messages: list, target_uid: str, max_n: int = 80) -> list:
    """Estrae fino a max_n messaggi del target ordinati per varieta' temporale.
    Saltiamo msg vuoti. Distribuzione: prendiamo a step costante per coprire
    l'arco temporale, non solo i piu' recenti.
    """
    target_msgs = [
        m for m in messages
        if isinstance(m, dict)
        and m.get("author_uid") == target_uid
        and (m.get("message") or m.get("ocr_text") or m.get("transcription"))
    ]
    if len(target_msgs) <= max_n:
        return target_msgs
    step = len(target_msgs) / max_n
    return [target_msgs[int(i * step)] for i in range(max_n)]
