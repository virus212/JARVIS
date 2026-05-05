# JARVIS — AI Orchestrator (FASE 4)

<div align="center">

**Quarto componente della Dark Triad suite. Cervello AI che orchestra TIH → Mihawk → Horcrux.**

*the thinker · evocato dal cerchio rituale*

[![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.0+-000.svg)](https://flask.palletsprojects.com/)
[![Anthropic](https://img.shields.io/badge/Claude-Opus%204.7-purple)](https://www.anthropic.com/)

</div>

---

## Cosa fa

JARVIS è un orchestratore AI con **3 ruoli**:

1. **Orchestrator** — dato `(channel, target_uid)`, costruisce un profilo Big Five del bersaglio,
   stima la "hit likelihood" della wordlist generata, sceglie il modello Claude più adatto al task,
   chiama Horcrux con i parametri ottimizzati, **e spiega il ragionamento**.

2. **Codex** — genera un identikit comportamentale strutturato (12 sezioni FLAT schema):
   Big Five (5 tratti + evidenze), schedule, social graph, locations, occupazione,
   interessi, tratti linguistici, **risposte agli "security questions" comuni**, risk factors.
   Schema flat per evitare errori "compiled grammar too large" del validator Anthropic.

3. **Decision logger + lifetime stats** — ogni chiamata API è loggata in
   `jarvis_decisions/<timestamp>.json` (riproducibilità tesi); lifetime stats
   (calls, tokens, cost) persistono in `jarvis_lifetime_stats.json`.

---

## 🆕 Novità v2.6 (2026-05-05) — quality patch

- 🚀 **Prompt caching corretto** (`claude_client.py`) — la versione precedente
  passava `cache_control` come kwarg top-level di `messages.create()`, sintassi
  non valida → la cache **non si attivava mai**. Ora `system` è una lista di
  blocchi `[{"type": "text", "text": ..., "cache_control": {"type": "ephemeral"}}]`
  e il blocco include anche lo schema JSON concatenato per garantire i ~1024 tok
  minimi richiesti da Anthropic per Opus/Sonnet 4.x. Atteso risparmio
  ~90% input tokens e ~85% latenza sulle call ripetute con lo stesso flow
  (codex/orchestrator). Verifica via `cache_read_input_tokens` nei
  `jarvis_decisions/*.json`.

---

## Stack

| Layer | Stack |
|-------|-------|
| **Backend** | Flask 3.0 (porta `5200`) |
| **AI** | Anthropic SDK · Claude Opus 4.7 default · Sonnet/Haiku auto-pick per task semplici |
| **Auth** | SSO `toji_sso` HMAC condiviso con TIH/Mihawk/Horcrux |
| **UI** | Vanilla JS, tema "Dark Triad" (nero + verde acqua) con runes/sigil ring |

---

## Avvio

```bash
cd /root/Desktop/JARVIS
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
.venv/bin/python web_app.py
```

oppure via launcher unificato dei 4 tool:

```bash
./TheDarkTriad start
```

Default credenziali: `toji` / `lilliv` (SSO automatico se hai già loggato su un altro tool).

---

## API endpoints

### Stato e controllo servizi

| Endpoint | Method | Descrizione |
|----------|--------|-------------|
| `/api/services/<id>/status` | GET | Health-check + URL host-aware (TIH/Mihawk/Horcrux) |
| `/api/services/<id>/start` | POST | Avvia un servizio in background |
| `/api/services/<id>/stop` | POST | Ferma un servizio |
| `/api/services/<id>/port` | POST `{port}` | Cambia porta (persiste in `/tmp/.dark_triad_ports.json`) |
| `/api/services/<id>/logs` | GET | Tail log |

### Orchestrator

| Endpoint | Method | Descrizione |
|----------|--------|-------------|
| `/api/orchestrate` | POST | `{channel, target_uid?, level, use_ml, extra_context}` → wordlist |
| `/api/codex` | POST | `{channel, target_uid?, extra_context}` → identikit Big Five |
| `/api/channels/<id>/users` | GET | Dropdown utenti del canale (legge `_users.json`) |
| `/api/wordlist/<channel>/<fmt>` | GET | Proxy verso Horcrux export (`txt`, `hashcat`, `john`, `json`) |

Body `/api/orchestrate`:
```json
{
  "channel": "Omar",
  "target_uid": "tg:user:660381754",
  "level": "auto",
  "use_ml": true,
  "extra_context": "Marco è cintura nera di judo, partner si chiama Lucia"
}
```

Risposta:
```json
{
  "ok": true,
  "level": "medium",
  "selected_features": ["names", "ner_persons", "ages_birth_years", "topics", "emoji_keywords"],
  "rationale": "Profilo socievole con strong digital footprint...",
  "hit_estimate": 0.74,
  "model_choice": "claude-opus-4-7",
  "wordlist_count": 3196,
  "preview": ["Marco", "Lucia1995", "marcobjj", "..."],
  "saved": "/path/to/wordlist.txt",
  "decision_log": "jarvis_decisions/2026-05-04T12-34-56.json"
}
```

---

## Hit estimator + model heuristic

JARVIS valuta la qualità del set feature **prima** di chiamare Horcrux:

- **`hit_estimate`** = somma pesata delle categorie selezionate
  (es. `leaked_passwords=0.45`, `names=0.15`, `ages_birth_years=0.10`, ...)
- **`model_choice`** dipende da `complexity_score 0-10`:
  - 0–3 → Haiku 4.5 (veloce, low-cost)
  - 4–7 → Sonnet 4.6 (default)
  - 8–10 → Opus 4.7 (max intelligence)

Override manuale via env `JARVIS_MODEL_DEFAULT`.

---

## Codex — schema FLAT

Per evitare l'errore Anthropic "compiled grammar too large" su nested objects con
constraints, Codex usa schema **flat** (no nesting). Esempio Big Five:

```json
{
  "openness_score": 0.78,
  "openness_evidence": "Discute spesso filosofia, viaggi, arte contemporanea",
  "conscientiousness_score": 0.62,
  "conscientiousness_evidence": "...",
  ...
  "risk_factors": [
    "high:reuse:menziona spesso 'la solita password'",
    "medium:weak:usa solo cifre nelle date"
  ]
}
```

Il frontend chiama `_to_nested(flat)` per re-strutturare in oggetti per il rendering.

---

## Variabili ambiente

| Var | Default | Descrizione |
|---|---|---|
| `JARVIS_PORT` | 5200 | porta Flask |
| `JARVIS_USER` / `JARVIS_PASS` | toji / lilliv | login |
| `JARVIS_SECRET` | random | Flask secret key |
| `ANTHROPIC_API_KEY` | (richiesto) | API key Anthropic |
| `JARVIS_MODEL_DEFAULT` | claude-opus-4-7 | modello default |
| `MIHAWK_BASE` | http://localhost:5000 | URL Mihawk |
| `HORCRUX_BASE` | http://localhost:5100 | URL Horcrux |
| `TIH_BASE` | http://localhost:5050 | URL TIH |

---

## File generati

```
JARVIS/
├── jarvis_decisions/<ts>.json     # un record per ogni call (riproducibilità tesi)
└── jarvis_lifetime_stats.json     # contatori cumulativi (calls, tokens, cost USD)
```

---

## Stato

✅ **Completato**: M1 scaffolding, M2 Orchestrator + hit estimator + model heuristic,
   M5 AI normalizer Codex, lifetime stats, panel "Hai info sul target?",
   wordlists manager link, integrazione PassGPT toggle.

🟡 **Roadmap post-tesi**: M3 Extractor browser (DOM injection WA Web/Telegram Web/Discord),
   M4 multi-tenant. Vedi anche **OBELISK** (modulo opsec VPN+Tor) in `/root/Desktop/AGENT_GUIDE.md`.

---

## Sibling projects

- 🌊 [TheInvisibleHand](https://github.com/virus212/The-Invisible-Hand) — extractor (Telegram, WhatsApp .zip/.crypt15/iOS backup, OCR, Whisper)
- 🩸 [Mihawk](https://github.com/virus212/Mihawk) — chat explorer & analyzer
- 🜲 [Horcrux](https://github.com/virus212/horcrux) — wordlist generator (PassGPT hybrid)
- 🧠 **JARVIS** *(this repo)* — AI orchestrator

---

## Etica

JARVIS è un orchestratore AI per **ricerca cybersecurity e penetration testing autorizzato**.
Tutti i decision log includono il prompt/output Claude per auditability.
Vedi disclaimer dei singoli tool.

---

## Author

**virus212** — *cybersecurity thesis project*
