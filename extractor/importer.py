"""JARVIS Extractor · importer JSON da Claude in Chrome (o altre fonti).

Riceve un JSON strutturato (estratto manualmente dal browser via Claude in
Chrome o altri strumenti) e lo converte in formato TIH:
  <Mihawk_dir>/<channel_name>/
    ├── _label.txt
    ├── messages.json
    ├── _users.json
    ├── _forward_map.json
    └── _mentions_map.json

Il vantaggio della modalità "external import": l'estrazione AI è gratuita
(usa l'abbonamento Claude Pro/Max dell'utente, non l'API), JARVIS si occupa
solo della normalizzazione/validazione/scrittura.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger("jarvis.importer")

VALID_PLATFORMS = {"whatsapp", "telegram", "discord", "reddit", "generic"}

# Sanitizzazione filename/UID
_FOLDER_UNSAFE = re.compile(r"[^A-Za-z0-9 _.-]+")
_NAME_SANITIZE = re.compile(r"[^A-Za-z0-9_]+")


def _safe_folder_name(title: str) -> str:
    title = _FOLDER_UNSAFE.sub("", title or "").strip() or "imported_chat"
    return title.replace(" - ", "_-_").replace(" ", "_")[:120]


def _sanitize_name(name: str) -> str:
    return _NAME_SANITIZE.sub("_", (name or "unknown")).strip("_").lower() or "unknown"


def _make_uid(platform: str, sender_name: str, scope: Optional[str] = None) -> str:
    """Costruisce author_uid stabile per la piattaforma.
    Senza ID reali (Claude in Chrome ha solo i display names), usiamo nome
    sanitizzato + scope per ridurre collision cross-chat.
    """
    sanitized = _sanitize_name(sender_name)
    if platform == "telegram":
        # Senza ID reale fallback su tg:name (non collide con tg:user:<id>)
        return f"tg:name:{sanitized}"
    if platform == "whatsapp":
        if scope:
            scope8 = hashlib.sha1(scope.encode("utf-8")).hexdigest()[:8]
            return f"wa:name:{scope8}:{sanitized}"
        return f"wa:name:{sanitized}"
    if platform == "discord":
        return f"discord:user:{sanitized}"
    if platform == "reddit":
        return f"reddit:user:{sanitized}"
    # generic
    return f"{platform}:name:{sanitized}"


def validate_payload(payload: dict) -> tuple[bool, str]:
    """Validazione strict prima di scrivere su disco."""
    if not isinstance(payload, dict):
        return False, "payload deve essere un oggetto JSON"
    platform = (payload.get("platform") or "").strip().lower()
    if platform not in VALID_PLATFORMS:
        return False, f"platform '{platform}' non valida (uso {sorted(VALID_PLATFORMS)})"
    channel_name = (payload.get("channel_name") or "").strip()
    if not channel_name:
        return False, "channel_name mancante"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False, "messages deve essere una lista non vuota"
    if len(messages) > 50000:
        return False, f"messages troppo grande ({len(messages)}; max 50000)"
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            return False, f"messages[{i}] non e' un oggetto"
        if not (m.get("text") or m.get("message")):
            # consenti msg vuoti se hanno almeno un sender (es. system msg)
            pass
        if not m.get("sender_name") and not m.get("user_display_name"):
            return False, f"messages[{i}] manca sender_name"
        if not m.get("date"):
            return False, f"messages[{i}] manca date"
    return True, ""


def _normalize_message(raw: dict, idx: int, platform: str, scope: str) -> dict:
    """Converte un msg JSON arbitrario nel formato TIH."""
    sender = (raw.get("sender_name") or raw.get("user_display_name") or "Sconosciuto").strip()
    text = (raw.get("text") or raw.get("message") or "").strip()
    date = raw.get("date") or ""
    msg_id = raw.get("id") or idx + 1

    out = {
        "_": "Message",
        "id": int(msg_id) if str(msg_id).isdigit() else idx + 1,
        "date": date,
        "message": text,
        "user_display_name": sender,
        "author_uid": _make_uid(platform, sender, scope=scope),
    }

    # Optional fields
    if raw.get("attachments"):
        out["attachments_external"] = raw["attachments"]
    if raw.get("reactions"):
        out["reactions_summary"] = raw["reactions"]
    if raw.get("forwarded_from"):
        out["forwarded_from"] = raw["forwarded_from"]

    return out


def import_external(payload: dict, mihawk_dir: Path) -> dict:
    """Scrive il payload in formato TIH e ritorna metadata.
    Ritorna {ok, channel_id, channel_name, messages_count, users_count, path}.
    """
    ok, err = validate_payload(payload)
    if not ok:
        return {"ok": False, "error": err}

    platform = payload["platform"].strip().lower()
    channel_name = payload["channel_name"].strip()
    folder_name = _safe_folder_name(channel_name)
    scope = f"{platform}:{folder_name}"  # per UID scoped

    target_dir = mihawk_dir / folder_name
    if target_dir.exists() and any(target_dir.iterdir()):
        # Cartella esiste già — aggiungiamo suffix per evitare overwrite
        counter = 2
        while (mihawk_dir / f"{folder_name}_{counter}").exists():
            counter += 1
        folder_name = f"{folder_name}_{counter}"
        target_dir = mihawk_dir / folder_name

    target_dir.mkdir(parents=True, exist_ok=True)

    # 1) messages.json
    messages = [_normalize_message(m, i, platform, scope) for i, m in enumerate(payload["messages"])]
    (target_dir / "messages.json").write_text(
        json.dumps(messages, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 2) _users.json (aggregato)
    users: dict[str, dict] = {}
    for m in messages:
        uid = m["author_uid"]
        date = m["date"]
        u = users.setdefault(uid, {
            "author_uid": uid,
            "display_names": [],
            "username_history": [],
            "first_seen": None,
            "last_seen": None,
            "message_count": 0,
            "media_count": 0,
            "reactions_received": {},
        })
        if m["user_display_name"] and m["user_display_name"] not in u["display_names"]:
            u["display_names"].append(m["user_display_name"])
        if date:
            if u["first_seen"] is None or date < u["first_seen"]:
                u["first_seen"] = date
            if u["last_seen"] is None or date > u["last_seen"]:
                u["last_seen"] = date
        u["message_count"] += 1
    (target_dir / "_users.json").write_text(
        json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 3) _label.txt
    (target_dir / "_label.txt").write_text(
        f"{channel_name} ({platform})", encoding="utf-8"
    )

    # 4) Empty maps for compat
    (target_dir / "_forward_map.json").write_text("{}", encoding="utf-8")
    (target_dir / "_mentions_map.json").write_text("{}", encoding="utf-8")

    # 5) Optional users override from payload (es. utenti esplicitamente forniti)
    if isinstance(payload.get("users"), dict):
        # Merge non-distruttivo: aggiunge metadata extra agli utenti esistenti
        for uid_key, info in payload["users"].items():
            if uid_key in users and isinstance(info, dict):
                users[uid_key].update({k: v for k, v in info.items() if k not in users[uid_key]})

    logger.info(
        f"imported {platform} channel '{channel_name}' "
        f"({len(messages)} msg, {len(users)} users) -> {target_dir}"
    )
    return {
        "ok": True,
        "channel_id": folder_name,
        "channel_name": channel_name,
        "platform": platform,
        "messages_count": len(messages),
        "users_count": len(users),
        "path": str(target_dir),
    }
