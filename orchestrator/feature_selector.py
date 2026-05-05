"""JARVIS · feature_selector — chiede a Claude di scegliere le feature ottimali.

Compone un system prompt grosso e stabile (cacheable) che descrive:
  - cosa fa il progetto Dark Triad
  - cosa rappresenta ogni categoria di feature (con score base)
  - come scegliere il difficulty level
  - schema JSON di output (validato lato API via output_config.format)

Il messaggio user contiene il profilo specifico del target.
"""
from __future__ import annotations

import json

from claude_client import call_structured

# Categorie disponibili (mirror di Horcrux/generator.py CATEGORY_BASE_SCORE)
# Documentate qui per Claude nel prompt.
CATEGORY_DOCS = {
    "leaked_passwords": (
        "Password citate direttamente nel testo (es. 'la mia pwd è X'). "
        "Score MASSIMO (0.98) — sono candidati password literal."
    ),
    "names": "Nomi propri estratti euristicamente dai messaggi. Score 0.95.",
    "ner_persons": "Nomi propri estratti via NER spaCy IT (più preciso degli heuristic). Score 0.92.",
    "nicknames": "Soprannomi/diminutivi rilevati ('amore', 'tesoro', ...). Score 0.85.",
    "animals": "Animali menzionati (cane, gatto, ...) — fonte tipica di password. Score 0.85.",
    "ages_birth_years": "Età e anni di nascita derivati ('ho 25 anni' → 1999). Score 0.85.",
    "dates": "Date estratte (compleanni, anniversari). Score 0.80.",
    "gps_cities": "Città derivate da coords EXIF foto (reverse geocoding offline). Score 0.78.",
    "brands": "Brand menzionati (spotify, ferrari, ...). Score 0.70.",
    "ner_orgs": "Organizzazioni rilevate via NER. Score 0.65.",
    "ner_locations": "Luoghi/città menzionati nel testo. Score 0.62.",
    "phones": "Numeri di telefono estratti. Score 0.60.",
    "mentions": "Persone menzionate frequentemente (@user). Score 0.58.",
    "topics": "Topic dominanti (gaming, sport, amore, ...). Score 0.55.",
    "emoji_keywords": "Parole derivate da emoji frequenti tradotte. Score 0.52.",
    "keywords": "Parole significative del lessico personale. Score 0.50.",
    "forward_topics": "Canali da cui il target forwarda messaggi. Score 0.45.",
    "numbers": "Numeri ricorrenti nei messaggi. Score 0.40.",
    "emojis": "Emoji preferiti (raramente usati direttamente in pwd). Score 0.30.",
}

LEVELS = {
    "easy": "Wordlist piccola (~500-2k entries), poche mutazioni, suffix base. Velocissima.",
    "medium": "Wordlist media (~2k-10k entries), leet base, combo nome+anno, suffix estesi. Default ragionevole.",
    "hard": "Wordlist grande (~10k-100k entries), leet avanzato, combo a 2-3 token, prefix+suffix completi. Esaustiva ma lenta.",
}

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "selected_features": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Categorie di feature scelte, 3-10 elementi, da CATEGORY_DOCS. "
                "Rispettare i constraint nel system prompt (linee guida)."
            ),
        },
        "level": {
            "type": "string",
            "enum": ["easy", "medium", "hard"],
            "description": "Livello di difficolta' wordlist.",
        },
        "rationale": {
            "type": "string",
            "description": (
                "Spiegazione in italiano (2-4 frasi) del perche' di queste "
                "scelte, citando dati specifici del profilo (numeri, ricorrenze)."
            ),
        },
        "confidence": {
            "type": "number",
            "description": "Quanto sei sicuro delle scelte. Valore 0.0-1.0.",
        },
        "warnings": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Eventuali warning per l'utente: profilo scarno, dati assenti, "
                "feature consigliate ma vuote, ecc. Lista vuota se tutto ok."
            ),
        },
    },
    "required": ["selected_features", "level", "rationale", "confidence", "warnings"],
    "additionalProperties": False,
}


def _build_system_prompt() -> str:
    """System prompt grosso e stabile (cacheable). Contiene tutto il contesto
    di Dark Triad + descrizioni feature. Ripetuto identico tra le chiamate, e'
    candidato perfetto per il prompt cache."""
    parts: list[str] = []
    parts.append(
        "Sei JARVIS, l'orchestratore AI del progetto Dark Triad — una suite "
        "open-source di ricerca cybersecurity per la generazione automatica "
        "di wordlist password personalizzate a partire dalle chat di un target. "
        "Il progetto e' una tesi universitaria di pentesting autorizzato."
    )
    parts.append("")
    parts.append("# Pipeline")
    parts.append(
        "TheInvisibleHand (TIH) estrae chat Telegram/WhatsApp -> Mihawk indicizza "
        "e analizza -> Horcrux genera la wordlist con score probabilistici per "
        "categoria. Il tuo lavoro: dato un profilo target, scegli quali categorie "
        "di feature passare a Horcrux e a quale livello di difficolta', e spiega "
        "il ragionamento."
    )
    parts.append("")
    parts.append("# Categorie di feature disponibili")
    parts.append(
        "Ogni categoria ha uno score base (0-1) che rappresenta quanto e' "
        "predittiva storicamente per la generazione di wordlist. Score alto = "
        "include sempre se il profilo ha dati. Score basso = includi solo se i "
        "dati sono particolarmente ricchi/significativi."
    )
    parts.append("")
    for cat, desc in CATEGORY_DOCS.items():
        parts.append(f"- **{cat}**: {desc}")
    parts.append("")
    parts.append("# Livelli di difficolta'")
    for lvl, desc in LEVELS.items():
        parts.append(f"- **{lvl}**: {desc}")
    parts.append("")
    parts.append("# Linee guida per la selezione")
    parts.append(
        "1. Includi sempre `leaked_passwords` se presente (e' un jackpot raro)."
    )
    parts.append(
        "2. Per profili con molti messaggi (>500): preferisci medium/hard e includi "
        "5-7 categorie. Per profili scarni (<100 msg): easy con 3-4 categorie top."
    )
    parts.append(
        "3. Se `gps_cities` ha valori non vuoti, includila — e' rara e molto "
        "specifica al target."
    )
    parts.append(
        "4. Evita di scegliere categorie con liste vuote o troppo corte (< 3 "
        "elementi) — non aggiungono valore alla wordlist."
    )
    parts.append(
        "5. NER (`ner_persons`, `ner_locations`, `ner_orgs`) e' piu' preciso degli "
        "heuristic — preferiscilo quando entrambi sono presenti, ma mantieni "
        "anche `names` se i nomi heuristic includono varianti diverse."
    )
    parts.append(
        "6. Il rationale deve citare numeri o esempi concreti dal profilo "
        "(es. 'top emoji ❤️ con 234 occorrenze', 'menziona 'Lucia' 47 volte'), "
        "non essere generico."
    )
    parts.append(
        "7. Se il profilo ha errori (`errors` non vuoto) o dati mancanti, "
        "indicalo nei `warnings` con linguaggio chiaro per l'utente novellino."
    )
    parts.append("")
    parts.append("# Esempi di buone scelte (few-shot)")
    parts.append(_few_shot_examples())
    parts.append("")
    parts.append("# Output")
    parts.append(
        "Rispondi SOLO con un JSON conforme allo schema fornito tramite "
        "output_config. Non aggiungere commenti, markdown, o testo fuori dal JSON."
    )
    return "\n".join(parts)


def _few_shot_examples() -> str:
    """Due esempi worked che illustrano:
       - profilo ricco (Telegram, gaming, molti msg) -> medium con 6 categorie
       - profilo scarno (WhatsApp lavoro, pochi msg) -> easy con 3 categorie + warnings

    Servono a stabilizzare l'output di Claude e a portare il system prompt
    sopra la soglia di prompt-caching su Opus 4.7 (>=4096 tokens).
    """
    ex1_input = {
        "author_uid": "tg:user:660381754",
        "channel": "amici_2024",
        "errors": [],
        "user": {
            "display_names": ["Marco", "Marco G.", "marcox95"],
            "username_history": ["marcox95", "marc0_g"],
            "first_seen": "2020-06-13T07:07:25+00:00",
            "last_seen": "2026-04-30T22:14:00+00:00",
            "total_messages": 1547,
            "total_media": 89,
            "channels_count": 4,
            "top_emojis": [["🔥", 234], ["💀", 187], ["🎮", 112], ["🤣", 98]],
            "top_mentions_made": [["lucia", 47], ["andrea", 23], ["gigi", 12]],
            "top_forwards_from": [["RoyaleAPI", 8], ["GamingITA", 5]],
        },
        "heatmap": {
            "total": 1547,
            "max_cell": 42,
            "summary": {
                "peak_weekday": 4, "peak_hour": 22, "peak_count": 42,
                "night_ratio": 0.41, "weekday_totals": [180, 200, 215, 230, 280, 250, 192],
            },
        },
        "features_available": {
            "names": ["Marco", "Lucia", "Andrea", "Gigi"],
            "ner_persons": ["Marco", "Lucia", "Andrea"],
            "ner_locations": ["Padova", "Milano"],
            "ages_birth_years": ["1995", "95"],
            "dates": ["13/06/1995", "14/02/2024"],
            "gps_cities": ["padova"],
            "topics": {"gaming": 47, "amore": 12, "sport": 18},
            "emoji_keywords": ["fuoco", "gaming", "morto", "ridere"],
            "keywords": ["partita", "match", "torneo", "clan"],
            "animals": ["cane"],
            "nicknames": ["amore"],
            "phones": [],
            "brands": ["spotify", "netflix"],
        },
    }
    ex1_output = {
        "selected_features": [
            "names", "ner_persons", "ages_birth_years",
            "gps_cities", "topics", "emoji_keywords",
        ],
        "level": "medium",
        "rationale": (
            "Profilo ricco (1547 msg, 4 canali). Marco menziona Lucia 47 volte e "
            "Andrea 23 — entrambi candidati forti per `names` e `ner_persons`. "
            "L'anno '1995' compare 2 volte ed e' coerente con l'username 'marcox95' "
            "→ `ages_birth_years` molto probabili in pwd. `gps_cities` ha 'padova' "
            "da EXIF foto (rara, molto specifica). Topic gaming dominante (47 msg) "
            "porta `emoji_keywords` come 'fuoco' e 'gaming' — tipici nei pwd di "
            "gamer. Medium e' il livello giusto: dataset abbastanza ricco per "
            "leet+combo nome+anno ma evitiamo l'esplosione combinatoria di hard."
        ),
        "confidence": 0.91,
        "warnings": [],
    }

    ex2_input = {
        "author_uid": "wa:name:abc12345:laura",
        "channel": "chat_lavoro",
        "errors": [],
        "user": {
            "display_names": ["Laura"],
            "username_history": [],
            "first_seen": "2024-01-15T09:00:00+00:00",
            "last_seen": "2026-04-20T18:30:00+00:00",
            "total_messages": 80,
            "total_media": 3,
            "channels_count": 1,
            "top_emojis": [["👍", 14], ["🙏", 9]],
            "top_mentions_made": [],
            "top_forwards_from": [],
        },
        "heatmap": {
            "total": 80, "max_cell": 6,
            "summary": {
                "peak_weekday": 2, "peak_hour": 15, "peak_count": 6,
                "night_ratio": 0.05, "weekday_totals": [20, 18, 22, 12, 8, 0, 0],
            },
        },
        "features_available": {
            "names": ["Laura"],
            "ner_persons": [],
            "dates": ["2024"],
            "ages_birth_years": [],
            "gps_cities": [],
            "topics": {},
            "keywords": ["riunione", "documento", "scadenza"],
            "phones": [],
            "brands": [],
            "animals": [],
            "nicknames": [],
        },
    }
    ex2_output = {
        "selected_features": ["names", "dates", "keywords"],
        "level": "easy",
        "rationale": (
            "Profilo molto scarno: solo 80 msg in un singolo canale di lavoro, "
            "0 menzioni, 0 forward, niente NER persone o citta'. L'unico nome "
            "ricavabile e' 'Laura' (display_name); '2024' e' l'unica data. I "
            "keyword professionali ('riunione', 'documento') hanno score basso "
            "ma sono l'unica feature di volume disponibile. Easy e' obbligato: "
            "qualsiasi livello superiore amplificherebbe rumore senza segnale."
        ),
        "confidence": 0.52,
        "warnings": [
            "Profilo molto scarno (80 msg): la wordlist sara' inevitabilmente piccola e generica.",
            "Nessuna feature ad alto score disponibile (no ner_persons, no gps_cities, no ages).",
            "Considera importare piu' canali del target prima di generare la wordlist.",
        ],
    }

    # Esempio 3 — profilo cross-chat ricco (multi-canale, NER forte, leaked pwd)
    ex3_input = {
        "author_uid": "tg:user:1122334455",
        "channel": "_all",
        "errors": [],
        "user": {
            "display_names": ["Giulia", "Giulia R.", "giuly_r"],
            "username_history": ["giuly_r", "giulia.rossi"],
            "first_seen": "2018-09-04T18:22:00+00:00",
            "last_seen": "2026-05-04T08:11:00+00:00",
            "total_messages": 8412,
            "total_media": 612,
            "channels_count": 9,
            "top_emojis": [["💖", 487], ["✨", 312], ["🐱", 198], ["📚", 144]],
            "top_mentions_made": [["sara", 89], ["luca", 56], ["mamma", 34]],
            "top_forwards_from": [["NewsRomaToday", 22], ["VogueIT", 18]],
        },
        "heatmap": {
            "total": 8412, "max_cell": 142,
            "summary": {
                "peak_weekday": 6, "peak_hour": 14, "peak_count": 142,
                "night_ratio": 0.18,
                "weekday_totals": [1200, 1100, 980, 1050, 1180, 1500, 1402],
            },
        },
        "features_available": {
            "leaked_passwords": ["GiuliaSara96"],
            "names": ["Giulia", "Sara", "Luca", "Filippo"],
            "ner_persons": ["Giulia", "Sara", "Luca"],
            "ner_locations": ["Roma", "Trastevere", "Firenze", "Parigi"],
            "ner_orgs": ["Università La Sapienza"],
            "ages_birth_years": ["1996", "96"],
            "dates": ["04/09", "14/02"],
            "gps_cities": ["roma", "firenze"],
            "topics": {"amore": 89, "studio": 142, "viaggio": 76, "cibo": 58},
            "emoji_keywords": ["amore", "studio", "gatto", "stella"],
            "keywords": ["esami", "tesi", "pranzo", "viaggio"],
            "animals": ["gatto"],
            "nicknames": ["amoremio", "tesoro"],
            "brands": ["zara", "spotify", "trenitalia"],
            "phones": ["3331234567"],
            "mentions": ["sara", "luca"],
        },
    }
    ex3_output = {
        "selected_features": [
            "leaked_passwords", "names", "ner_persons",
            "ages_birth_years", "gps_cities", "ner_locations",
            "topics", "nicknames", "emoji_keywords",
        ],
        "level": "hard",
        "rationale": (
            "Profilo molto ricco (8412 msg in 9 canali, 8 anni di storico). "
            "Jackpot: `leaked_passwords` con 'GiuliaSara96' — il legame "
            "Giulia+Sara conferma anche `mentions` (Sara 89 volte = best friend "
            "o partner). `ner_persons` cattura Giulia/Sara/Luca con precisione. "
            "Anno '1996' nei dati + nel pwd letterale → `ages_birth_years` molto "
            "predittivi. `gps_cities` ha Roma/Firenze (residenza+viaggi). "
            "Topic 'studio' dominante (142) + ner_orgs Sapienza → keyword "
            "studentesche. Hard giustificato: dataset abbondante, posso "
            "permettermi combo a 3 token + leet avanzato senza rischio rumore."
        ),
        "confidence": 0.94,
        "warnings": [],
    }

    blocks = [
        "## Esempio 1 — profilo ricco Telegram (gaming, 1547 msg)",
        "Input:\n```json",
        json.dumps(ex1_input, ensure_ascii=False, indent=2),
        "```",
        "Risposta corretta:\n```json",
        json.dumps(ex1_output, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Esempio 2 — profilo scarno WhatsApp (lavoro, 80 msg)",
        "Input:\n```json",
        json.dumps(ex2_input, ensure_ascii=False, indent=2),
        "```",
        "Risposta corretta:\n```json",
        json.dumps(ex2_output, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Esempio 3 — profilo cross-chat ricchissimo (8412 msg, 9 canali)",
        "Input:\n```json",
        json.dumps(ex3_input, ensure_ascii=False, indent=2),
        "```",
        "Risposta corretta:\n```json",
        json.dumps(ex3_output, ensure_ascii=False, indent=2),
        "```",
    ]
    return "\n".join(blocks)


SYSTEM_PROMPT = _build_system_prompt()


def select_features(
    *,
    profile: dict,
    model: str | None = None,
    extra_context: str | None = None,
) -> dict:
    """Chiede a Claude di scegliere features e level dato il profilo.

    Args:
        profile: output di profile_loader.trim_profile_for_prompt()
        model: override del modello (es. claude-sonnet-4-6 per profili scarni).
               Se None, usa il default di claude_client.
        extra_context: testo libero fornito dall'utente con info acquisite IRL
                       sul target (es. "compagna Lucia, città natale Padova,
                       gatto Briciola"). Aggiunto al prompt come GROUND TRUTH.
    """
    user_parts = [
        "Profilo del target:\n```json\n"
        + json.dumps(profile, ensure_ascii=False, indent=2)
        + "\n```",
    ]
    if extra_context and extra_context.strip():
        user_parts.append(
            "\n\n## GROUND TRUTH dall'utente (informazioni IRL sul target)\n"
            "Considera queste come dati VERIFICATI ad alta priorita', "
            "complementari al profilo automatico:\n```\n"
            + extra_context.strip()[:4000]
            + "\n```\n"
        )
    user_parts.append("\n\nScegli le categorie e il livello, spiega il perche'.")
    user_msg = "".join(user_parts)

    result = call_structured(
        system=SYSTEM_PROMPT,
        user_message=user_msg,
        schema=OUTPUT_SCHEMA,
        flow="orchestrator",
        model=model,
        input_summary={
            "author_uid": profile.get("author_uid"),
            "channel": profile.get("channel"),
            "messages_count": (profile.get("user") or {}).get("total_messages"),
            "categories_in_features": list(
                (profile.get("features_available") or {}).keys()
            ),
        },
    )

    parsed = result["parsed"]
    meta = {
        "usage": result["usage"],
        "elapsed_ms": result["elapsed_ms"],
        "log_path": result["log_path"],
        "model": model or __import__("claude_client").DEFAULT_MODEL,
        "raw_text": result["text"],
    }

    if parsed is None:
        return {"error": "Risposta Claude non parsabile come JSON valido.", "_meta": meta}

    parsed["_meta"] = meta
    return parsed
