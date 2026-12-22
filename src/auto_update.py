"""Sincronizador automático com a branch main do repositório GitHub."""
from __future__ import annotations

import io
import os
import re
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
    Verifica a branch `main` no GitHub (via git-upload-pack, sem rate-limit da API).
    Se houver commit mais novo, baixa o zip e atualiza `src/` e `ui/` em
    %LOCALAPPDATA%\\PortalAsfaltoSaneago\\app.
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

    def _activate_cache() -> None:
        if os.path.isdir(os.path.join(app_dir, "src")) and app_dir not in sys.path:
            sys.path.insert(0, app_dir)

    def _get(url: str, headers: dict[str, str], timeout: int) -> requests.Response:
        proxy_candidates: list[dict[str, str] | None] = [
            None,  # env / sistema
            {"http": "http://127.0.0.1:3128", "https": "http://127.0.0.1:3128"},
            {"http": "http://proxyinterior.saneago.com.br:8080", "https": "http://proxyinterior.saneago.com.br:8080"},
        ]
        last_exc: Exception | None = None
        for px in proxy_candidates:
            try:
                r = requests.get(url, headers=headers, timeout=timeout, proxies=px)
                if r.ok:
                    return r
            except Exception as exc:
                last_exc = exc
        if last_exc:
            raise last_exc
        raise RuntimeError("Falha ao acessar GitHub")

    try:
        refs_url = f"https://github.com/{repo}.git/info/refs?service=git-upload-pack"
        r = _get(refs_url, headers={"User-Agent": "git/2.40.0"}, timeout=4)

        m = re.search(rf"([0-9a-f]{{40}})\s+refs/heads/{re.escape(branch)}", r.text)
        remote_sha = m.group(1) if m else ""
        if not remote_sha:
            _activate_cache()
            return "Auto-update: SHA remoto indisponível; usando versão local."

        if remote_sha == local_sha and os.path.isdir(os.path.join(app_dir, "src")):
            _activate_cache()
            return f"Auto-update: código atualizado com GitHub main ({remote_sha[:7]})."

        zip_url = f"https://github.com/{repo}/archive/refs/heads/{branch}.zip"
        zr = _get(zip_url, headers={"User-Agent": "PortalAsfaltoSaneago/1.0"}, timeout=20)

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
