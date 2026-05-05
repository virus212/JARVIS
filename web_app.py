#!/usr/bin/env python3
"""JARVIS · AI Orchestrator + Extractor (FASE 4 della Dark Triad).

Flask app porta 5200. SSO condiviso con TIH/Mihawk/Horcrux.

Due ruoli:
  - /orchestrator → genera wordlist target via Mihawk + Horcrux + Claude
  - /extractor    → estrae chat da web app via DOM/JS injection (M3+)

L'autenticazione e' la stessa SSO toji: una volta loggati su uno dei 4 tool,
gli altri auto-loggano.
"""
from __future__ import annotations

import logging
import os
import secrets
from datetime import timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, session, url_for

import requests

from sso import (
    write_token as sso_write,
    read_token as sso_read,
    clear_token as sso_clear,
)
from orchestrator.profile_loader import load_profile, trim_profile_for_prompt
from orchestrator.feature_selector import select_features
from orchestrator.codex import build_codex, sample_target_messages
from orchestrator.hit_estimator import estimate_hit_likelihood, select_model_heuristic
from extractor.importer import import_external, VALID_PLATFORMS
import services as svc_ctl

# ── Config ─────────────────────────────────────────────────────────────────
APP_DIR = Path(__file__).resolve().parent

USERNAME = os.environ.get("JARVIS_USER", "toji")
PASSWORD = os.environ.get("JARVIS_PASS", "lilliv")
USING_DEFAULT_CREDS = (USERNAME == "toji" and PASSWORD == "lilliv")

PORT = int(os.environ.get("JARVIS_PORT", 5200))

MIHAWK_BASE = os.environ.get("MIHAWK_BASE", "http://localhost:5000")
HORCRUX_BASE = os.environ.get("HORCRUX_BASE", "http://localhost:5100")
TIH_BASE = os.environ.get("TIH_BASE", "http://localhost:5050")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
DEFAULT_MODEL = os.environ.get("JARVIS_MODEL_DEFAULT", "claude-opus-4-7")
FAST_MODEL = os.environ.get("JARVIS_MODEL_FAST", "claude-haiku-4-5")

# ── Logger ────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s · jarvis · %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("jarvis")

# ── App ────────────────────────────────────────────────────────────────────
app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = os.environ.get("JARVIS_SECRET") or secrets.token_hex(32)
app.permanent_session_lifetime = timedelta(hours=12)

logger.info(f"JARVIS starting · port={PORT} · model={DEFAULT_MODEL}")
if USING_DEFAULT_CREDS:
    logger.warning("⚠️  USING DEFAULT CREDENTIALS (toji/lilliv) — change JARVIS_USER/JARVIS_PASS!")
if not ANTHROPIC_API_KEY:
    logger.warning("⚠️  ANTHROPIC_API_KEY non settata — l'orchestrator non funzionera' fino a quando non la imposti")


# ── Auth helpers ──────────────────────────────────────────────────────────
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authed"):
            sso_tok = sso_read()
            if sso_tok:
                session.permanent = True
                session["authed"] = True
                session["sso_user"] = sso_tok.get("user", "")
                logger.info(
                    f"SSO auto-login as '{sso_tok.get('user')}' "
                    f"(from {sso_tok.get('issued_by','?')})"
                )
            else:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "auth required"}), 401
                return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def jarvis_activated_required(view):
    """Gate: la pagina e' usabile solo se l'utente ha cliccato 'ATTIVA JARVIS'
    e ha accettato il warning sul costo Claude API. La sessione tiene il flag.
    """
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("jarvis_active"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "JARVIS non attivato. Acconsenti al costo dalla home."}), 403
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapped


# ── Lifetime stats persistenti (sopravvivono ai restart di JARVIS) ──────────
_LIFETIME_STATS_FILE = APP_DIR / "jarvis_lifetime_stats.json"


def _load_lifetime_stats() -> dict:
    if not _LIFETIME_STATS_FILE.exists():
        return {"calls": 0, "tokens_in": 0, "tokens_out": 0,
                "estimated_eur": 0.0, "by_model": {}, "first_call": None,
                "last_call": None}
    try:
        import json as _json
        return _json.loads(_LIFETIME_STATS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"calls": 0, "tokens_in": 0, "tokens_out": 0,
                "estimated_eur": 0.0, "by_model": {}, "first_call": None,
                "last_call": None}


def _save_lifetime_stats(stats: dict) -> None:
    import json as _json
    try:
        _LIFETIME_STATS_FILE.write_text(
            _json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as e:
        logger.warning(f"impossibile salvare lifetime stats: {e}")


def _session_stats() -> dict:
    """Statistiche di sessione corrente + lifetime totali."""
    lifetime = _load_lifetime_stats()
    return {
        "calls": session.get("jarvis_calls", 0),
        "tokens_in": session.get("jarvis_tokens_in", 0),
        "tokens_out": session.get("jarvis_tokens_out", 0),
        "estimated_eur": session.get("jarvis_estimated_eur", 0.0),
        "lifetime": {
            "calls": lifetime.get("calls", 0),
            "tokens_in": lifetime.get("tokens_in", 0),
            "tokens_out": lifetime.get("tokens_out", 0),
            "estimated_eur": lifetime.get("estimated_eur", 0.0),
            "by_model": lifetime.get("by_model", {}),
            "first_call": lifetime.get("first_call"),
            "last_call": lifetime.get("last_call"),
        },
    }


def _record_call(usage: dict, model: str) -> None:
    """Aggiorna i contatori di sessione + lifetime dopo una chiamata Claude."""
    import time as _time
    in_tok = usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
    cache_r = usage.get("cache_read_input_tokens", 0)
    out_tok = usage.get("output_tokens", 0)
    # Pricing approx (USD per 1M token)
    if "opus" in model:
        in_price = 5.00
        out_price = 25.00
    elif "sonnet" in model:
        in_price = 3.00
        out_price = 15.00
    else:
        in_price = 1.00
        out_price = 5.00
    cost_usd = (
        (in_tok / 1_000_000) * in_price
        + (cache_r / 1_000_000) * (in_price * 0.1)
        + (out_tok / 1_000_000) * out_price
    )
    cost_eur = cost_usd * 0.92

    # Session counters
    session["jarvis_calls"] = session.get("jarvis_calls", 0) + 1
    session["jarvis_tokens_in"] = session.get("jarvis_tokens_in", 0) + in_tok + cache_r
    session["jarvis_tokens_out"] = session.get("jarvis_tokens_out", 0) + out_tok
    session["jarvis_estimated_eur"] = round(
        session.get("jarvis_estimated_eur", 0.0) + cost_eur, 4
    )

    # Lifetime persistente
    lifetime = _load_lifetime_stats()
    now_iso = _time.strftime("%Y-%m-%dT%H-%M-%S")
    lifetime["calls"] = lifetime.get("calls", 0) + 1
    lifetime["tokens_in"] = lifetime.get("tokens_in", 0) + in_tok + cache_r
    lifetime["tokens_out"] = lifetime.get("tokens_out", 0) + out_tok
    lifetime["estimated_eur"] = round(lifetime.get("estimated_eur", 0.0) + cost_eur, 4)
    if not lifetime.get("first_call"):
        lifetime["first_call"] = now_iso
    lifetime["last_call"] = now_iso
    by_m = lifetime.setdefault("by_model", {})
    m_stat = by_m.setdefault(model, {"calls": 0, "tokens_in": 0, "tokens_out": 0, "estimated_eur": 0.0})
    m_stat["calls"] += 1
    m_stat["tokens_in"] += in_tok + cache_r
    m_stat["tokens_out"] += out_tok
    m_stat["estimated_eur"] = round(m_stat["estimated_eur"] + cost_eur, 4)
    _save_lifetime_stats(lifetime)


# ── Routes ─────────────────────────────────────────────────────────────────
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        sso_tok = sso_read()
        if sso_tok:
            session.permanent = True
            session["authed"] = True
            session["sso_user"] = sso_tok.get("user", "")
            return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        if (request.form.get("username") == USERNAME and
                request.form.get("password") == PASSWORD):
            session.permanent = True
            session["authed"] = True
            session["sso_user"] = USERNAME
            sso_write(USERNAME, app_name="jarvis")
            logger.info(f"Login + SSO write by '{USERNAME}'")
            return redirect(url_for("index"))
        error = "Credenziali errate"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    user = session.get("sso_user", "?")
    session.clear()
    sso_clear()
    logger.info(f"Logout + SSO clear by '{user}'")
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    """Dashboard centrale Dark Triad."""
    return render_template(
        "index.html",
        user=session.get("sso_user", "?"),
        api_ready=bool(ANTHROPIC_API_KEY),
        jarvis_active=bool(session.get("jarvis_active")),
        stats=_session_stats(),
    )


@app.route("/orchestrator")
@login_required
@jarvis_activated_required
def orchestrator_page():
    return render_template(
        "orchestrator.html",
        user=session.get("sso_user", "?"),
        api_ready=bool(ANTHROPIC_API_KEY),
        stats=_session_stats(),
    )


@app.route("/codex")
@login_required
@jarvis_activated_required
def codex_page():
    return render_template(
        "codex.html",
        user=session.get("sso_user", "?"),
        api_ready=bool(ANTHROPIC_API_KEY),
        stats=_session_stats(),
    )


@app.route("/extractor")
@login_required
def extractor_page():
    """Estrazione AI-mediata via Claude in Chrome — non usa API a pagamento,
    quindi NON richiede activation gate."""
    return render_template(
        "extractor.html",
        user=session.get("sso_user", "?"),
        stats=_session_stats(),
    )


# ── Attivazione/disattivazione JARVIS (gate costo Claude) ──────────────────
@app.route("/api/jarvis/activate", methods=["POST"])
@login_required
def api_jarvis_activate():
    """L'utente ha cliccato 'ATTIVA JARVIS' e accettato il warning costo."""
    if not ANTHROPIC_API_KEY:
        return jsonify({"error": "ANTHROPIC_API_KEY non impostata sul server"}), 503
    session.permanent = True
    session["jarvis_active"] = True
    session["jarvis_activated_at"] = int(__import__("time").time())
    logger.info(f"JARVIS attivato da '{session.get('sso_user')}'")
    return jsonify({"ok": True, "active": True})


@app.route("/api/jarvis/deactivate", methods=["POST"])
@login_required
def api_jarvis_deactivate():
    session["jarvis_active"] = False
    return jsonify({"ok": True, "active": False})


@app.route("/api/jarvis/status")
@login_required
def api_jarvis_status():
    return jsonify({
        "active": bool(session.get("jarvis_active")),
        "api_ready": bool(ANTHROPIC_API_KEY),
        "model": DEFAULT_MODEL,
        "stats": _session_stats(),
    })


# ── Grimorio: preview ultime decisioni di JARVIS ────────────────────────────
@app.route("/api/grimoire")
@login_required
def api_grimoire():
    """Restituisce le ultime N decisioni dal log jarvis_decisions/."""
    n = max(1, min(int(request.args.get("n", 5)), 50))
    decisions_dir = APP_DIR / "jarvis_decisions"
    if not decisions_dir.exists():
        return jsonify({"entries": []})
    files = sorted(
        decisions_dir.glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:n]
    out = []
    import json as _json
    for f in files:
        try:
            data = _json.loads(f.read_text(encoding="utf-8"))
            preview = ""
            if isinstance(data.get("parsed"), dict):
                preview = data["parsed"].get("rationale") or ""
            elif data.get("response_text"):
                preview = data["response_text"][:200]
            out.append({
                "timestamp": data.get("timestamp"),
                "flow": data.get("flow"),
                "model": data.get("model"),
                "preview": (preview[:240] + "...") if len(preview) > 240 else preview,
                "file": f.name,
            })
        except (OSError, ValueError):
            continue
    return jsonify({"entries": out})


# ── Controllo dei 3 artefatti ───────────────────────────────────────────────
def _client_host() -> str:
    """Hostname che il client sta usando per chiamare JARVIS — usato per
    costruire link a Mihawk/TIH/Horcrux che funzionino sia su localhost
    che da LAN (192.168.x.x). Risolve i redirect rotti in bridge networking."""
    # request.host include porta — vogliamo solo l'hostname
    h = (request.host or "").split(":", 1)[0] or "localhost"
    return h


@app.route("/api/services")
@login_required
def api_services():
    return jsonify(svc_ctl.get_all_status(host_hint=_client_host()))


@app.route("/api/services/<svc_id>/status")
@login_required
def api_service_status(svc_id: str):
    if svc_id not in svc_ctl.SERVICES:
        return jsonify({"error": "unknown service"}), 404
    return jsonify(svc_ctl.get_status(svc_id, host_hint=_client_host()))


@app.route("/api/services/<svc_id>/<action>", methods=["POST"])
@login_required
def api_service_action(svc_id: str, action: str):
    if svc_id not in svc_ctl.SERVICES:
        return jsonify({"error": "unknown service"}), 404
    if action not in svc_ctl.VALID_ACTIONS:
        return jsonify({"error": f"invalid action (use {sorted(svc_ctl.VALID_ACTIONS)})"}), 400
    if action == "start":
        result = svc_ctl.start_service(svc_id)
    elif action == "stop":
        result = svc_ctl.stop_service(svc_id)
    elif action == "restart":
        result = svc_ctl.restart_service(svc_id)
    return jsonify(result)


@app.route("/api/services/<svc_id>/log")
@login_required
def api_service_log(svc_id: str):
    if svc_id not in svc_ctl.SERVICES:
        return jsonify({"error": "unknown service"}), 404
    n = max(1, min(int(request.args.get("n", 50)), 500))
    return jsonify({"service": svc_id, "lines": svc_ctl.tail_log(svc_id, n)})


TIH_OUTPUT_DIR = Path(os.environ.get(
    "TIH_OUTPUT_DIR",
    str(Path.home() / "Desktop" / "Mihawk---chat-explorer-and-analyzer-main"),
))


# ── Extractor: import esterno (Claude in Chrome → JSON → TIH) ───────────────
@app.route("/api/import/external", methods=["POST"])
@login_required
def api_import_external():
    # Non richiede activation gate: l'estrazione e' a costo zero (avviene nel
    # browser dell'utente con il suo abbonamento, non chiamiamo Claude API).
    """Riceve payload JSON estratto da Claude in Chrome (o altro) e lo
    converte in formato TIH dentro la dir di Mihawk.
    Body schema:
      {
        platform: "whatsapp"|"telegram"|"discord"|"reddit"|"generic",
        channel_name: str,
        messages: [{id?, date, sender_name, text, ...}, ...],
        users?: dict (optional)
      }
    """
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "JSON body mancante o malformato"}), 400

    if not TIH_OUTPUT_DIR.is_dir():
        return jsonify({
            "error": f"TIH_OUTPUT_DIR non esiste: {TIH_OUTPUT_DIR}",
        }), 500

    result = import_external(payload, TIH_OUTPUT_DIR)
    if not result.get("ok"):
        return jsonify(result), 400

    # Trigger Mihawk refresh cosi' la nuova chat appare subito
    try:
        requests.post(f"{MIHAWK_BASE}/api/refresh", timeout=5)
    except requests.RequestException as e:
        logger.warning(f"Mihawk refresh fallito: {e}")
        result["mihawk_refresh_warning"] = str(e)

    return jsonify(result)


@app.route("/api/import/platforms")
@login_required
def api_import_platforms():
    """Lista delle piattaforme supportate per l'extractor."""
    return jsonify({"platforms": sorted(VALID_PLATFORMS)})


@app.route("/api/services/<svc_id>/port", methods=["POST"])
@login_required
def api_service_set_port(svc_id: str):
    """Modifica la porta del servizio. Body: {port: int, restart: bool}."""
    if svc_id not in svc_ctl.SERVICES:
        return jsonify({"error": "unknown service"}), 404
    data = request.get_json(silent=True) or {}
    try:
        port = int(data.get("port", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "porta non valida"}), 400

    result = svc_ctl.set_port(svc_id, port)
    if not result.get("ok"):
        return jsonify(result), 400

    # Restart automatico se il servizio era running e l'utente lo richiede (default: True)
    if data.get("restart", True) and result.get("needs_restart"):
        restart_result = svc_ctl.restart_service(svc_id)
        result["restart"] = restart_result
    return jsonify(result)


# ── Health & status ───────────────────────────────────────────────────────
@app.route("/health")
def health():
    """Endpoint pubblico per il launcher TheDarkTriad e per monitor uptime."""
    return jsonify({
        "status": "ok",
        "service": "jarvis",
        "port": PORT,
        "api_ready": bool(ANTHROPIC_API_KEY),
        "default_model": DEFAULT_MODEL,
    })


@app.route("/api/status")
@login_required
def api_status():
    return jsonify({
        "user": session.get("sso_user"),
        "api_ready": bool(ANTHROPIC_API_KEY),
        "default_model": DEFAULT_MODEL,
        "fast_model": FAST_MODEL,
        "endpoints": {
            "mihawk": MIHAWK_BASE,
            "horcrux": HORCRUX_BASE,
            "tih": TIH_BASE,
        },
    })


# ── Helper: lista canali per UI ─────────────────────────────────────────────
@app.route("/api/channels")
@login_required
def api_channels():
    """Proxy verso Mihawk /api/channels per popolare il dropdown UI."""
    try:
        r = requests.get(f"{MIHAWK_BASE}/api/channels", timeout=5)
        r.raise_for_status()
        return jsonify(r.json())
    except requests.RequestException as e:
        logger.warning(f"Proxy /api/channels fallito: {e}")
        return jsonify({"error": f"Mihawk non raggiungibile: {e}"}), 502


@app.route("/api/codex", methods=["POST"])
@login_required
@jarvis_activated_required
def api_codex():
    """Costruisce l'identikit (Codex) di un target via Claude.
    Body JSON: {target_uid, channel}
    """
    if not ANTHROPIC_API_KEY:
        return jsonify({"error": "ANTHROPIC_API_KEY non impostata"}), 503

    data = request.get_json(silent=True) or {}
    target_uid = (data.get("target_uid") or "").strip()
    channel = (data.get("channel") or "").strip()
    extra_context = (data.get("extra_context") or "").strip()
    if not target_uid or not channel:
        return jsonify({"error": "target_uid e channel sono obbligatori"}), 400

    logger.info(f"Codex request: uid={target_uid} channel={channel}")

    # 1) Profilo aggregato (uguale al Rito)
    raw_profile = load_profile(
        author_uid=target_uid,
        channel=channel,
        mihawk_base=MIHAWK_BASE,
        horcrux_base=HORCRUX_BASE,
    )
    profile = trim_profile_for_prompt(raw_profile)

    # 2) Messaggi raw del target dal canale (per stile/sentiment) — leggiamo direttamente dal disco
    import json as _json
    msgs_path = TIH_OUTPUT_DIR / channel / "messages.json"
    sample = []
    if msgs_path.exists():
        try:
            all_msgs = _json.loads(msgs_path.read_text(encoding="utf-8"))
            sample = sample_target_messages(all_msgs, target_uid, max_n=80)
        except (OSError, ValueError) as e:
            logger.warning(f"impossibile leggere messages.json di {channel}: {e}")

    if not sample:
        return jsonify({
            "error": (
                "Nessun messaggio del target reperito. Il target_uid esiste in "
                "questo canale? "
            ),
        }), 400

    # 3) Costruisci l'identikit
    try:
        codex = build_codex(
            profile=profile, sample_messages=sample, extra_context=extra_context or None,
        )
    except RuntimeError as e:
        return jsonify({"error": str(e), "kind": "auth"}), 503
    except Exception as e:
        from claude_client import ClaudeCallError
        if isinstance(e, ClaudeCallError):
            status = {"auth": 401, "rate_limit": 429, "bad_request": 400, "server": 502, "network": 502}.get(e.kind, 500)
            return jsonify({"error": e.message, "kind": e.kind}), status
        logger.exception(f"Codex fallito: {e}")
        return jsonify({"error": f"errore inatteso: {e}"}), 500

    meta = codex.get("_meta", {}) if isinstance(codex, dict) else {}
    if meta.get("usage"):
        _record_call(meta["usage"], meta.get("model", DEFAULT_MODEL))

    if "error" in codex:
        return jsonify({
            "error": codex["error"],
            "raw_text": meta.get("raw_text", ""),
            "stats": _session_stats(),
        }), 502

    return jsonify({
        "codex": {k: v for k, v in codex.items() if k != "_meta"},
        "meta": meta,
        "stats": _session_stats(),
        "sample_size": len(sample),
    })


@app.route("/api/wordlist/<channel_id>/<fmt>")
@login_required
def api_wordlist_export(channel_id: str, fmt: str):
    """Proxy verso Horcrux /api/export per scaricare la wordlist generata.
    Formati: txt | hashcat | john | json. Stream pass-through del file.
    """
    if fmt not in {"txt", "hashcat", "john", "json"}:
        return jsonify({"error": f"formato '{fmt}' non valido"}), 400
    try:
        upstream = requests.get(
            f"{HORCRUX_BASE}/api/export/{channel_id}/{fmt}",
            stream=True,
            timeout=30,
        )
    except requests.RequestException as e:
        return jsonify({"error": f"Horcrux non raggiungibile: {e}"}), 502

    if upstream.status_code != 200:
        return jsonify({"error": f"Horcrux ha risposto {upstream.status_code}"}), 502

    # Pass-through stream con stesso content-type e Content-Disposition se presente
    from flask import Response
    headers = {}
    ct = upstream.headers.get("Content-Type", "text/plain; charset=utf-8")
    cd = upstream.headers.get("Content-Disposition")
    if cd:
        headers["Content-Disposition"] = cd
    else:
        ext = "txt" if fmt in ("txt", "hashcat", "john") else fmt
        headers["Content-Disposition"] = f'attachment; filename="{channel_id}_wordlist.{ext}"'
    return Response(
        upstream.iter_content(chunk_size=8192),
        content_type=ct,
        headers=headers,
    )


@app.route("/api/channels/<channel_id>/users")
@login_required
def api_channel_users(channel_id: str):
    """Lista utenti di un canale (legge _users.json) per popolare il dropdown
    target nel Rito di Evocazione. Sorted by message_count desc.
    Path-traversal safe: scarta channel_id che escono dalla TIH_OUTPUT_DIR."""
    import json as _json
    # safe resolve
    try:
        target = (TIH_OUTPUT_DIR / channel_id).resolve()
        target.relative_to(TIH_OUTPUT_DIR.resolve())
    except (ValueError, OSError):
        return jsonify({"error": "channel id invalido"}), 400
    if not target.is_dir():
        return jsonify({"error": "canale non trovato"}), 404

    users_file = target / "_users.json"
    if not users_file.exists():
        # canale legacy senza users — segnaliamo
        return jsonify({"users": [], "legacy": True})
    try:
        users_dict = _json.loads(users_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return jsonify({"users": [], "error": "_users.json malformato"}), 500

    out = []
    for uid, info in (users_dict or {}).items():
        if not isinstance(info, dict):
            continue
        names = info.get("display_names") or []
        out.append({
            "author_uid": uid,
            "display_name": names[0] if names else uid.rsplit(":", 1)[-1],
            "all_names": names,
            "message_count": int(info.get("message_count", 0)),
            "media_count": int(info.get("media_count", 0)),
            "first_seen": info.get("first_seen"),
            "last_seen": info.get("last_seen"),
        })
    out.sort(key=lambda u: -u["message_count"])
    return jsonify({"users": out, "legacy": False})


# ── Endpoint principale: orchestrazione wordlist ────────────────────────────
@app.route("/api/orchestrate", methods=["POST"])
@login_required
@jarvis_activated_required
def api_orchestrate():
    """Flusso 1: dato target_uid + channel, JARVIS sceglie feature via Claude
    e chiama Horcrux per generare la wordlist.

    Body JSON: {target_uid: str, channel: str}
    Response: {
        rationale: str, selected_features: [...], level: str,
        confidence: float, warnings: [...],
        wordlist: {count, preview, saved_path, drop_stats},
        meta: {model, elapsed_ms, log_path, usage}
    }
    """
    if not ANTHROPIC_API_KEY:
        return jsonify({"error": "ANTHROPIC_API_KEY non impostata sul server JARVIS"}), 503

    data = request.get_json(silent=True) or {}
    target_uid = (data.get("target_uid") or "").strip()
    channel = (data.get("channel") or "").strip()
    user_level_override = (data.get("level") or "auto").strip().lower()
    if user_level_override not in ("auto", "easy", "medium", "hard"):
        user_level_override = "auto"
    extra_context = (data.get("extra_context") or "").strip()

    if not target_uid or not channel:
        return jsonify({"error": "target_uid e channel sono obbligatori"}), 400

    logger.info(f"Orchestrate request: uid={target_uid} channel={channel} level={user_level_override}")

    # 1. Carica profilo da Mihawk + Horcrux
    raw_profile = load_profile(
        author_uid=target_uid,
        channel=channel,
        mihawk_base=MIHAWK_BASE,
        horcrux_base=HORCRUX_BASE,
    )
    if raw_profile.get("horcrux_features") is None:
        return jsonify({
            "error": "Impossibile estrarre feature da Horcrux per questa coppia (uid, channel).",
            "details": raw_profile.get("errors", []),
        }), 502

    # 2. Riduce il profilo per il prompt
    profile = trim_profile_for_prompt(raw_profile)

    # 2b. Hit-likelihood estimate (deterministico, ex-ante)
    horcrux_features = raw_profile.get("horcrux_features") or {}
    hit_estimate = estimate_hit_likelihood(
        horcrux_features,
        message_count=(profile.get("user") or {}).get("total_messages", 0),
    )

    # 2c. Model selection heuristic
    model_choice = select_model_heuristic(profile)
    selected_model = model_choice["model"]

    # 3. Claude sceglie features + level + rationale
    try:
        decision = select_features(
            profile=profile, model=selected_model, extra_context=extra_context or None,
        )
    except RuntimeError as e:
        # API key mancante o config init fallita
        return jsonify({"error": str(e), "kind": "auth"}), 503
    except Exception as e:
        # Importa qui per evitare circular: ClaudeCallError vive in claude_client
        from claude_client import ClaudeCallError
        if isinstance(e, ClaudeCallError):
            status = {
                "auth": 401,
                "rate_limit": 429,
                "bad_request": 400,
                "server": 502,
                "network": 502,
                "schema": 502,
            }.get(e.kind, 500)
            logger.warning(f"Claude {e.kind}: {e.message}")
            return jsonify({"error": e.message, "kind": e.kind}), status
        logger.exception(f"Claude call fallita: {e}")
        return jsonify({"error": f"Errore inatteso: {e}", "kind": "unknown"}), 500

    # Registra usage anche su decisione fallita (i token sono stati spesi)
    meta = decision.get("_meta", {}) if isinstance(decision, dict) else {}
    if meta.get("usage"):
        _record_call(meta["usage"], meta.get("model", DEFAULT_MODEL))

    if "error" in decision:
        return jsonify({
            "error": decision["error"],
            "raw_text": meta.get("raw_text", ""),
            "stats": _session_stats(),
        }), 502

    # 4. Genera wordlist via Horcrux con i parametri scelti
    selected = decision.get("selected_features", [])
    feature_subset = {k: v for k, v in horcrux_features.items() if k in selected}

    # Level: se l'utente ha specificato un override, sovrascrive la scelta di Claude
    if user_level_override != "auto":
        effective_level = user_level_override
    else:
        effective_level = decision.get("level", "medium")

    use_ml = bool(data.get("use_ml", False))
    gen_payload = {
        "channel": channel,
        "level": effective_level,
        "features": feature_subset,
        "use_ml": use_ml,
    }
    try:
        gen_resp = requests.post(
            f"{HORCRUX_BASE}/api/generate",
            json=gen_payload,
            timeout=30,
        )
        gen_resp.raise_for_status()
        wordlist_data = gen_resp.json()
    except requests.RequestException as e:
        logger.warning(f"Horcrux /api/generate fallito: {e}")
        return jsonify({
            "error": f"Horcrux ha rifiutato la generazione: {e}",
            "decision": decision,
        }), 502

    return jsonify({
        "rationale": decision.get("rationale"),
        "selected_features": selected,
        "level_chosen_by_claude": decision.get("level"),
        "level_used": effective_level,
        "level_overridden_by_user": (user_level_override != "auto"),
        "confidence": decision.get("confidence"),
        "warnings": decision.get("warnings", []),
        "wordlist": {
            "count": wordlist_data.get("count"),
            "preview": wordlist_data.get("preview", [])[:30],
            "saved_path": wordlist_data.get("saved"),
            "drop_stats": wordlist_data.get("drop_stats", {}),
        },
        "hit_likelihood": hit_estimate,
        "model_choice": model_choice,
        "meta": meta,
        "stats": _session_stats(),
    })


# ── Entry point ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=False)
