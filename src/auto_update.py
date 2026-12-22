"""Sincronizador automático com a branch main do repositório GitHub."""
from __future__ import annotations

import io
import os
import shutil
import sys
import zipfile
from typing import Optional

import requests

GITHUB_REPO = os.environ.get("ASFALTO_GITHUB_REPO", "engmarcosjr/Portal-Asfalto-Saneago")
GITHUB_BRANCH = os.environ.get("ASFALTO_GITHUB_BRANCH", "main")


def _app_cache_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PortalAsfaltoSaneago", "app")


def sync_from_github(
    repo: str = GITHUB_REPO,
    branch: str = GITHUB_BRANCH,
) -> Optional[str]:
    """
    Verifica a branch `main` no GitHub. Se houver commit mais novo, baixa o zip
    e atualiza `src/` e `ui/` em %LOCALAPPDATA%\\PortalAsfaltoSaneago\\app.
    Retorna mensagem de status para o log.
    """
    app_dir = _app_cache_dir()
    ver_file = os.path.join(app_dir, "version.txt")
    local_sha = ""
    if os.path.isfile(ver_file):
        try:
            with open(ver_file, "r", encoding="utf-8") as f:
                local_sha = f.read().strip()
        except Exception:
            local_sha = ""

    # Ativa o cache local no sys.path se já existir
    def _activate_cache() -> None:
        if os.path.isdir(os.path.join(app_dir, "src")) and app_dir not in sys.path:
            sys.path.insert(0, app_dir)

    try:
        api_url = f"https://api.github.com/repos/{repo}/commits/{branch}"
        r = requests.get(
            api_url,
            headers={"Accept": "application/vnd.github.v3+json", "User-Agent": "PortalAsfaltoSaneago/1.0"},
            timeout=5,
        )
        if not r.ok:
            _activate_cache()
            return f"Auto-update: offline/sem resposta do GitHub (HTTP {r.status_code}); usando versão local."

        remote_sha = str(r.json().get("sha") or "").strip()
        if not remote_sha:
            _activate_cache()
            return "Auto-update: SHA remoto indisponível; usando versão local."

        if remote_sha == local_sha and os.path.isdir(os.path.join(app_dir, "src")):
            _activate_cache()
            return f"Auto-update: código atualizado com GitHub main ({remote_sha[:7]})."

        zip_url = f"https://github.com/{repo}/archive/refs/heads/{branch}.zip"
        zr = requests.get(zip_url, headers={"User-Agent": "PortalAsfaltoSaneago/1.0"}, timeout=20)
        if not zr.ok:
            _activate_cache()
            return f"Auto-update: falha ao baixar atualização ({zr.status_code}); usando versão local."

        os.makedirs(app_dir, exist_ok=True)
        tmp_dir = app_dir + "_tmp"
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir, exist_ok=True)

        with zipfile.ZipFile(io.BytesIO(zr.content)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                parts = member.filename.split("/", 1)
                if len(parts) < 2:
                    continue
                rel = parts[1]
                if not (rel.startswith("src/") or rel.startswith("ui/")):
                    continue
                dest = os.path.join(tmp_dir, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(member) as src_f, open(dest, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)

        for folder in ("src", "ui"):
            src_sub = os.path.join(tmp_dir, folder)
            dst_sub = os.path.join(app_dir, folder)
            if os.path.isdir(src_sub):
                if os.path.exists(dst_sub):
                    shutil.rmtree(dst_sub, ignore_errors=True)
                shutil.move(src_sub, dst_sub)

        shutil.rmtree(tmp_dir, ignore_errors=True)
        with open(ver_file, "w", encoding="utf-8") as f:
            f.write(remote_sha)

        _activate_cache()
        return f"Auto-update: atualizado automaticamente para GitHub main ({remote_sha[:7]})."
    except Exception as exc:
        _activate_cache()
        return f"Auto-update: erro ao verificar GitHub ({exc}); usando versão local."
