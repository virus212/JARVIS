"""JARVIS · stima probabilistica P(password reale nel wordlist).

Heuristic deterministico (non LLM-based) basato sulla densita' e qualita'
delle feature estratte. Output: score 0-1 + breakdown delle ragioni
+ categoria human-readable.

Note: e' una stima ex-ante (prima del crack reale). Per la tesi serve
proprio per giustificare il rationale "perche' questa wordlist potrebbe
funzionare", senza pretendere accuratezza statistica.
"""
from __future__ import annotations

# Pesi per ogni categoria feature: contributo MASSIMO al score di hit likelihood.
# Tarati a mano in base a esperienza pratica con CUPP-style: leaked_passwords è
# il jackpot, NER persons/dates contribuiscono molto, emoji da soli quasi nulla.
_FEATURE_WEIGHTS = {
    "leaked_passwords":   0.45,   # jackpot: password literal trovate
    "names":              0.15,
    "ner_persons":        0.12,   # leggermente sotto names (overlap)
    "ages_birth_years":   0.10,
    "dates":              0.08,
    "gps_cities":         0.08,   # raro ma molto specifico
    "nicknames":          0.07,
    "ner_locations":      0.05,
    "topics":             0.04,
    "emoji_keywords":     0.03,
    "brands":             0.03,
    "phones":             0.03,
    "ner_orgs":           0.02,
    "animals":            0.02,
    "mentions":           0.02,
    "keywords":           0.02,
    "forward_topics":     0.01,
}


def _category_strength(items, max_count: int = 10) -> float:
    """Forza relativa di una categoria: 0 se vuota, 1 se ha >=max_count items.
    Per dict (es. topics), conta le chiavi."""
    if not items:
        return 0.0
    if isinstance(items, dict):
        n = len(items)
    else:
        n = len(items)
    return min(1.0, n / max_count)


def estimate_hit_likelihood(features: dict, message_count: int = 0) -> dict:
    """Stima P(la password reale e' nel wordlist generato dal Rito).

    Args:
        features: dict prodotto da Horcrux /api/extract
        message_count: numero totale di messaggi del target

    Returns:
        {
          "estimate": float 0-1,
          "category": "very_low|low|medium|high|very_high",
          "breakdown": [{"factor": str, "contrib": float, "count": int, "note": str}],
          "summary": str,
        }
    """
    score = 0.0
    breakdown = []

    for cat, max_weight in _FEATURE_WEIGHTS.items():
        items = features.get(cat)
        strength = _category_strength(items)
        if strength <= 0:
            continue
        contrib = round(max_weight * strength, 3)
        score += contrib
        n = len(items) if items else 0
        breakdown.append({
            "factor": cat,
            "count": n,
            "contrib": contrib,
            "max_possible": max_weight,
        })

    # Bonus volume messaggi (proxy di "ricchezza" semantica)
    if message_count >= 1000:
        bonus = 0.06
        score += bonus
        breakdown.append({"factor": "message_volume_high", "count": message_count, "contrib": bonus})
    elif message_count >= 200:
        bonus = 0.03
        score += bonus
        breakdown.append({"factor": "message_volume_medium", "count": message_count, "contrib": bonus})
    elif message_count >= 50:
        bonus = 0.01
        score += bonus
        breakdown.append({"factor": "message_volume_low", "count": message_count, "contrib": bonus})

    # Cap a 0.95 (non promettiamo certezza)
    score = min(0.95, score)

    # Sort breakdown by contribution desc
    breakdown.sort(key=lambda x: -x["contrib"])

    # Category label
    if   score >= 0.65: cat = "very_high"
    elif score >= 0.45: cat = "high"
    elif score >= 0.25: cat = "medium"
    elif score >= 0.10: cat = "low"
    else:               cat = "very_low"

    # Summary leggibile
    top = breakdown[0] if breakdown else None
    if top and top["factor"] == "leaked_passwords":
        summary = (
            f"Stima alta: {top['count']} password literal trovate nel testo. "
            "Probabilita' significativa che la password reale sia direttamente "
            "in cima alla wordlist."
        )
    elif score >= 0.45:
        summary = (
            "Profilo ricco di segnali (NER persone, anni, citta'). "
            "Buone chance che la password sia tra le prime mille candidate."
        )
    elif score >= 0.25:
        summary = (
            "Profilo medio: la wordlist coprira' lo spazio probabile ma "
            "potrebbe servire un livello hard per emergere la password reale."
        )
    else:
        summary = (
            "Profilo scarno: feature ad alto score quasi assenti. "
            "Wordlist probabilmente generica, hit rate atteso basso."
        )

    return {
        "estimate": round(score, 3),
        "category": cat,
        "breakdown": breakdown[:8],   # top 8 contributors
        "summary": summary,
    }


# ───────────────────────────────────────────────────────────────────────────
# Model selection heuristic
# ───────────────────────────────────────────────────────────────────────────

def select_model_heuristic(profile: dict, available_default: str = "claude-opus-4-7") -> dict:
    """Sceglie il modello Claude in base alla complessita' del profilo.

    Logica:
      - profilo scarno (<100 msg, <5 categorie con dati): Haiku (cheap)
      - profilo medio (100-1000 msg): Sonnet
      - profilo ricco (>1000 msg, leaked_passwords presente, multi-canale): Opus

    Returns: {model, rationale, complexity_score}
    """
    user = profile.get("user") or {}
    feats = profile.get("features_available") or {}

    msg_count = user.get("total_messages", 0) or 0
    channels_count = user.get("channels_count", 1) or 1
    has_leaked = bool(feats.get("leaked_passwords"))
    rich_categories = sum(1 for v in feats.values() if v and (
        len(v) >= 3 if isinstance(v, (list, dict)) else False
    ))

    # Score complessita' 0-10
    score = 0
    if msg_count > 1000: score += 4
    elif msg_count > 200: score += 2
    elif msg_count > 50: score += 1
    if channels_count > 3: score += 2
    elif channels_count > 1: score += 1
    if has_leaked: score += 2
    if rich_categories >= 8: score += 2
    elif rich_categories >= 5: score += 1

    # Selezione
    if score >= 6:
        model = "claude-opus-4-7"
        rationale = (
            f"Profilo molto ricco (msg={msg_count}, canali={channels_count}, "
            f"categorie ricche={rich_categories}{', leaked pwd presenti' if has_leaked else ''}): "
            "uso Opus 4.7 per ragionamento profondo e selezione feature ottimale."
        )
    elif score >= 3:
        model = "claude-sonnet-4-6"
        rationale = (
            f"Profilo medio (msg={msg_count}, categorie ricche={rich_categories}): "
            "uso Sonnet 4.6 — ragionamento solido a costo ridotto rispetto a Opus."
        )
    else:
        model = "claude-haiku-4-5"
        rationale = (
            f"Profilo scarno (msg={msg_count}, categorie ricche={rich_categories}): "
            "uso Haiku 4.5 — task semplice, basso costo."
        )

    return {
        "model": model,
        "rationale": rationale,
        "complexity_score": score,
        "factors": {
            "messages": msg_count,
            "channels": channels_count,
            "rich_categories": rich_categories,
            "has_leaked_passwords": has_leaked,
        },
    }
