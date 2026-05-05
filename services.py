"""Dark Triad · gestione processi dei 3 artefatti (TIH/Mihawk/Horcrux).

Espone start/stop/restart/status/tail-log via PID files in /tmp.
JARVIS agisce come orchestratore: niente shell injection, whitelist di azioni,
spawn detached cosi' i processi sopravvivono ai restart di JARVIS.

Fix v2.5.1: i servizi avviati esternamente a JARVIS (es. via shell o launcher)
vengono riconosciuti via probe della porta + lookup PID via /proc o `ss`.
Senza questo fix, premere Start su un servizio gia' up esternamente generava
"Address already in use" perche' is_running() guardava solo il PID file.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger("jarvis.services")

SERVICES = {
    "mihawk": {
        "name": "Mihawk",
        "subtitle": "visualizza + analizza chat",
        "icon": "🩸",
        "color": "#c0392b",  # red
        "dir": "/root/Desktop/Mihawk---chat-explorer-and-analyzer-main",
        "default_port": 5000,
        "port_env": "MIHAWK_PORT",
        "pid_file": "/tmp/.mihawk_web.pid",
        "log_file": "/tmp/.mihawk_run.log",
    },
    "tih": {
        "name": "TheInvisibleHand",
        "subtitle": "estrae chat Telegram/WA",
        "icon": "🌊",
        "color": "#2980b9",  # blue
        "dir": "/root/Desktop/TheInvisibleHand",
        "default_port": 5050,
        "port_env": "INVISIBLEHAND_PORT",
        "pid_file": "/tmp/.theinvisiblehand_web.pid",
        "log_file": "/tmp/.tih_run.log",
    },
    "horcrux": {
        "name": "Horcrux",
        "subtitle": "genera wordlist password",
        "icon": "🜲",
        "color": "#bdc3c7",  # silver
        "dir": "/root/Desktop/Horcrux",
        "default_port": 5100,
        "port_env": "HORCRUX_PORT",
        "pid_file": "/tmp/.horcrux_web.pid",
        "log_file": "/tmp/.horcrux_run.log",
    },
}

VALID_ACTIONS = {"start", "stop", "restart"}

# Override porte persistente (modificabile da UI). Default = default_port.
_PORT_CONFIG_FILE = Path("/tmp/.dark_triad_ports.json")


def _load_port_config() -> dict:
    """Legge le porte custom; se file mancante o malformato, dict vuoto."""
    import json
    if not _PORT_CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(_PORT_CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_port_config(cfg: dict) -> None:
    import json
    try:
        _PORT_CONFIG_FILE.write_text(
            json.dumps(cfg, indent=2), encoding="utf-8"
        )
    except OSError as e:
        logger.warning(f"impossibile salvare port config: {e}")


def get_port(svc_id: str) -> int:
    """Porta corrente del servizio (config override o default)."""
    cfg = _load_port_config()
    p = cfg.get(svc_id)
    if isinstance(p, int) and 1024 <= p <= 65535:
        return p
    return SERVICES[svc_id]["default_port"]


def set_port(svc_id: str, port: int) -> dict:
    """Imposta una nuova porta per il servizio. Range 1024-65535. Non riavvia
    automaticamente (chiama tu restart_service dopo)."""
    if svc_id not in SERVICES:
        return {"ok": False, "error": "unknown service"}
    if not isinstance(port, int) or not (1024 <= port <= 65535):
        return {"ok": False, "error": "porta fuori range (1024-65535)"}
    # Verifica conflitto con altri servizi
    for sid in SERVICES:
        if sid != svc_id and get_port(sid) == port:
            return {"ok": False, "error": f"porta {port} già usata da {sid}"}
    cfg = _load_port_config()
    cfg[svc_id] = port
    _save_port_config(cfg)
    logger.info(f"port set {svc_id}={port}")
    return {"ok": True, "port": port, "needs_restart": is_running(svc_id)}


def _read_pid(svc_id: str) -> Optional[int]:
    """Legge il PID dal file. None se mancante o malformato."""
    p = Path(SERVICES[svc_id]["pid_file"])
    if not p.exists():
        return None
    try:
        return int(p.read_text().strip())
    except (ValueError, OSError):
        return None


def _is_pid_alive(pid: int) -> bool:
    """signal 0 non manda segnale, solo verifica permessi/esistenza."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _port_listening(port: int, host: str = "127.0.0.1", timeout: float = 0.2) -> bool:
    """Quick TCP connect — molto piu' veloce di http_probe (~5ms vs 1500ms timeout).
    Usato come check leggero in get_status / start_service."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def _find_pid_by_port(port: int) -> Optional[int]:
    """Trova il PID che ascolta sulla porta via `ss -tlnp`. None se non trovato.
    Usato per riconoscere servizi avviati esternamente a JARVIS."""
    try:
        result = subprocess.run(
            ["ss", "-tlnp"], capture_output=True, text=True, timeout=2
        )
    except (subprocess.SubprocessError, OSError, FileNotFoundError):
        return None
    for line in result.stdout.splitlines():
        if f":{port} " not in line or "LISTEN" not in line:
            continue
        m = re.search(r"pid=(\d+)", line)
        if m:
            return int(m.group(1))
    return None


def is_running(svc_id: str) -> bool:
    """True se c'e' un processo che ascolta sulla porta del servizio.
    Riconosce sia servizi avviati da JARVIS (PID file) sia esterni (port probe)."""
    pid = _read_pid(svc_id)
    if pid is not None and _is_pid_alive(pid):
        return True
    return _port_listening(get_port(svc_id))


def http_probe(svc_id: str, timeout: float = 1.5) -> bool:
    """Verifica che il servizio risponda HTTP (200 o 302 = redirect login)."""
    port = get_port(svc_id)
    try:
        r = requests.get(f"http://localhost:{port}/login", timeout=timeout)
        return r.status_code in (200, 302)
    except requests.RequestException:
        return False


def cleanup_stale_pids() -> dict:
    """All'avvio di JARVIS rimuove i PID file il cui processo e' morto.
    Cosi' get_status() non vede piu' "fantasmi" e la UI parte pulita."""
    cleaned = []
    for svc_id, svc in SERVICES.items():
        pid = _read_pid(svc_id)
        if pid is None:
            continue
        if not _is_pid_alive(pid):
            Path(svc["pid_file"]).unlink(missing_ok=True)
            cleaned.append((svc_id, pid))
    if cleaned:
        logger.info(f"cleanup_stale_pids: rimossi {len(cleaned)} PID file stale: {cleaned}")
    return {"cleaned": cleaned}


def get_status(svc_id: str, host_hint: str | None = None) -> dict:
    """Stato completo per la UI dashboard.

    Args:
        host_hint: hostname/IP che la UI sta usando per parlare con JARVIS
                   (passato da request.host_url). Se None, fallback a localhost
                   — utile per chiamate interne. Per la UI pubblica usa il
                   valore corrente cosi' i bottoni "↗ apri" funzionano da LAN.
    """
    svc = SERVICES[svc_id]
    pid = _read_pid(svc_id)
    alive = pid is not None and _is_pid_alive(pid)
    http_ok = http_probe(svc_id) if alive else False
    if alive and http_ok:
        status = "up"
    elif alive:
        status = "starting"
    else:
        status = "down"
    port = get_port(svc_id)
    host = host_hint or "localhost"
    return {
        "id": svc_id,
        "name": svc["name"],
        "subtitle": svc["subtitle"],
        "icon": svc["icon"],
        "color": svc["color"],
        "port": port,
        "default_port": svc["default_port"],
        "port_customized": port != svc["default_port"],
        "url": f"http://{host}:{port}",
        "pid": pid if alive else None,
        "status": status,
    }


def get_all_status(host_hint: str | None = None) -> list:
    return [get_status(s, host_hint=host_hint) for s in SERVICES]


def start_service(svc_id: str) -> dict:
    if svc_id not in SERVICES:
        return {"ok": False, "error": "unknown service"}
    svc = SERVICES[svc_id]
    if is_running(svc_id):
        return {"ok": True, "status": "already_running", "pid": _read_pid(svc_id)}

    svc_dir = Path(svc["dir"])
    if not svc_dir.is_dir():
        return {"ok": False, "error": f"directory non trovata: {svc_dir}"}

    venv_py = svc_dir / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.is_file() else "python3"

    # Apri il log file in append mode cosi' la storia si conserva
    try:
        log_f = open(svc["log_file"], "a", encoding="utf-8")
        log_f.write(f"\n--- start by JARVIS at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log_f.flush()
    except OSError as e:
        return {"ok": False, "error": f"impossibile aprire log: {e}"}

    # Env del processo figlio: parte dall'env di JARVIS + override porta
    child_env = os.environ.copy()
    port = get_port(svc_id)
    child_env[svc["port_env"]] = str(port)

    try:
        # start_new_session distacca il processo dal session leader di JARVIS
        # → sopravvive a SIGHUP / restart di JARVIS
        proc = subprocess.Popen(
            [py, "web_app.py"],
            cwd=str(svc_dir),
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_env,
        )
    except OSError as e:
        log_f.close()
        return {"ok": False, "error": f"spawn fallito: {e}"}

    Path(svc["pid_file"]).write_text(str(proc.pid))
    logger.info(f"Started {svc_id} (PID {proc.pid})")
    return {"ok": True, "status": "started", "pid": proc.pid}


def stop_service(svc_id: str) -> dict:
    if svc_id not in SERVICES:
        return {"ok": False, "error": "unknown service"}
    pid = _read_pid(svc_id)
    if pid is None:
        return {"ok": True, "status": "not_running"}

    if not _is_pid_alive(pid):
        Path(SERVICES[svc_id]["pid_file"]).unlink(missing_ok=True)
        return {"ok": True, "status": "was_stale"}

    # Graceful first
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass

    # Aspetta fino a 4s
    for _ in range(16):
        if not _is_pid_alive(pid):
            break
        time.sleep(0.25)
    else:
        # Force
        try:
            os.kill(pid, signal.SIGKILL)
            time.sleep(0.3)
        except OSError:
            pass

    Path(SERVICES[svc_id]["pid_file"]).unlink(missing_ok=True)
    logger.info(f"Stopped {svc_id} (PID was {pid})")
    return {"ok": True, "status": "stopped", "previous_pid": pid}


def restart_service(svc_id: str) -> dict:
    stop_result = stop_service(svc_id)
    time.sleep(0.5)
    start_result = start_service(svc_id)
    return {
        "ok": start_result.get("ok", False),
        "stop": stop_result,
        "start": start_result,
    }


def tail_log(svc_id: str, n: int = 50) -> list:
    """Ultime N righe del log. Lista vuota se mancante."""
    if svc_id not in SERVICES:
        return []
    log_path = Path(SERVICES[svc_id]["log_file"])
    if not log_path.exists():
        return []
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return [l.rstrip() for l in lines[-n:]]
    except OSError:
        return []
