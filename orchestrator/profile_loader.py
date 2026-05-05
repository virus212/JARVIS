"""JARVIS · profile_loader — colleziona tutto cio' che ci serve sul target.

Chiama:
  - Mihawk /api/user/<author_uid>      → profilo aggregato cross-chat
  - Mihawk /api/heatmap/_all/<uid>     → pattern attivita' 7x24
  - Horcrux /api/extract?channel=&author=  → feature estraibili dal canale

I tre risultati vengono uniti in un dizionario "profile" passato al
feature_selector. SSO: usiamo il token toji condiviso via cookie.
"""
from __future__ import annotations

import logging
from typing import Optional

import requests

logger = logging.getLogger("jarvis.profile")

DEFAULT_TIMEOUT = 8.0


def _get_json(url: str, cookies: Optional[dict] = None) -> Optional[dict]:
    try:
        r = requests.get(url, cookies=cookies or {}, timeout=DEFAULT_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"GET {url} fallito: {e}")
        return None


def load_profile(
    *,
    author_uid: str,
    channel: str,
    mihawk_base: str,
    horcrux_base: str,
    cookies: Optional[dict] = None,
) -> dict:
    """Aggrega profilo + heatmap + feature.

    Returns dict {
        "author_uid", "channel",
        "mihawk_user": {...} | None,
        "heatmap": {...} | None,
        "horcrux_features": {...} | None,
        "errors": [list di errori non-fatali]
    }
    """
    errors = []

    # 1. Profilo cross-chat
    user_url = f"{mihawk_base}/api/user/{author_uid}"
    mihawk_user = _get_json(user_url, cookies=cookies)
    if mihawk_user is None:
        errors.append(f"Mihawk user profile non disponibile ({user_url})")

    # 2. Heatmap attivita'
    hm_url = f"{mihawk_base}/api/heatmap/_all/{author_uid}"
    heatmap = _get_json(hm_url, cookies=cookies)
    if heatmap is None:
        errors.append(f"Mihawk heatmap non disponibile ({hm_url})")

    # 3. Features estratte da Horcrux per canale + autore
    feat_url = f"{horcrux_base}/api/extract?channel={channel}&author={author_uid}"
    features = _get_json(feat_url, cookies=cookies)
    if features is None:
        errors.append(f"Horcrux features non disponibili ({feat_url})")

    return {
        "author_uid": author_uid,
        "channel": channel,
        "mihawk_user": mihawk_user,
        "heatmap": heatmap,
        "horcrux_features": features,
        "errors": errors,
    }


def trim_profile_for_prompt(profile: dict, *, max_items_per_category: int = 15) -> dict:
    """Riduce la dimensione del profilo prima di mandarlo a Claude.

    Le feature di Horcrux possono contenere centinaia di voci per categoria;
    per il prompt bastano i top-N. Mihawk user puo' avere lunghi array; teniamo
    solo gli aggregati piu' significativi.
    """
    out: dict = {
        "author_uid": profile.get("author_uid"),
        "channel": profile.get("channel"),
        "errors": profile.get("errors", []),
    }

    user = profile.get("mihawk_user") or {}
    if user:
        out["user"] = {
            "display_names": user.get("display_names", [])[:5],
            "username_history": user.get("username_history", [])[:5],
            "first_seen": user.get("first_seen"),
            "last_seen": user.get("last_seen"),
            "total_messages": user.get("total_messages"),
            "total_media": user.get("total_media"),
            "channels_count": len(user.get("channels", []) or []),
            "top_emojis": (user.get("top_emojis") or [])[:10],
            "top_mentions_made": (user.get("top_mentions_made") or [])[:8],
            "top_forwards_from": (user.get("top_forwards_from") or [])[:5],
        }

    hm = profile.get("heatmap") or {}
    if hm:
        out["heatmap"] = {
            "total": hm.get("total"),
            "max_cell": hm.get("max_cell"),
            # Niente la grid intera (168 numeri); riassumo
            "summary": _summarize_heatmap(hm.get("grid") or []),
        }

    feats = profile.get("horcrux_features") or {}
    if feats:
        # Tieni solo i top-N per categorie liste, e tieni i count per topic dict
        trimmed: dict = {}
        for k, v in feats.items():
            if isinstance(v, list):
                trimmed[k] = v[:max_items_per_category]
            elif isinstance(v, dict):
                # es. topics: {"gaming": 5, ...} → top by value
                top = sorted(v.items(), key=lambda kv: -kv[1])[:max_items_per_category]
                trimmed[k] = dict(top)
            else:
                trimmed[k] = v
        out["features_available"] = trimmed

    return out


def _summarize_heatmap(grid: list) -> dict:
    """Da griglia 7x24 ricava: peak_hour, peak_weekday, night_activity_ratio."""
    if not grid or len(grid) != 7:
        return {}
    flat = [(d, h, c) for d, row in enumerate(grid) for h, c in enumerate(row)]
    if not flat:
        return {}
    total = sum(c for _, _, c in flat) or 1
    peak = max(flat, key=lambda x: x[2])
    night = sum(c for _, h, c in flat if h < 6 or h >= 22) / total
    weekday_totals = [sum(row) for row in grid]
    return {
        "peak_weekday": peak[0],   # 0=lun, 6=dom
        "peak_hour": peak[1],
        "peak_count": peak[2],
        "night_ratio": round(night, 3),
        "weekday_totals": weekday_totals,
    }
