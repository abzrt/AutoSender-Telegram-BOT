"""Penyimpanan terpusat kredensial login web/aplikasi (Lensa Ops/TACC, WFM FLOW, OSS/NOSSA)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


def _cred_file(state_dir: Path | None) -> Path | None:
    return (state_dir / "service_credentials.json") if state_dir is not None else None


def load_service_credential(state_dir: Path | None, service: str) -> tuple[str, str]:
    """Ambil (user, pass) tersimpan untuk service tertentu dari data/service_credentials.json."""
    path = _cred_file(state_dir)
    if path is None or not path.exists():
        return "", ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        item = data.get(service) if isinstance(data, dict) else None
        if isinstance(item, dict):
            return str(item.get("user") or "").strip(), str(item.get("pass") or "").strip()
    except Exception:
        pass
    return "", ""


def _sync_dotenv_vars(updates: dict[str, str], env_path: Path | None = None) -> None:
    """Sinkronkan perubahan kredensial ke file .env lokal (jika ada) agar tetap bertahan setelah restart."""
    target = env_path or (Path.cwd() / ".env")
    if not target.exists():
        return
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except Exception:
        return

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        matched_key = None
        for k in list(remaining.keys()):
            if re.match(rf"^\s*{re.escape(k)}\s*=", line):
                matched_key = k
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")

    try:
        target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def save_service_credential(
    state_dir: Path | None,
    service: str,
    *,
    user: str,
    password: str,
    env_user: str,
    env_pass: str,
) -> tuple[str, str]:
    """Simpan (user, password) ke service_credentials.json, os.environ, dan .env."""
    clean_pass = (password or "").strip()
    if not clean_pass:
        raise ValueError("Password baru tidak boleh kosong.")
    clean_user = (user or "").strip()

    updates: dict[str, str] = {env_pass: clean_pass}
    os.environ[env_pass] = clean_pass
    if clean_user:
        os.environ[env_user] = clean_user
        updates[env_user] = clean_user

    path = _cred_file(state_dir)
    if path is not None:
        all_data: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    all_data = loaded
            except Exception:
                all_data = {}
        all_data[service] = {"user": clean_user, "pass": clean_pass}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    _sync_dotenv_vars(updates)
    return clean_user, clean_pass
