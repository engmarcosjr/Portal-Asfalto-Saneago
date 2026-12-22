"""Ponto de entrada do executável Portal Asfalto Saneago."""
from __future__ import annotations

import sys

from src.auto_update import sync_from_github

if __name__ == "__main__":
    # Verifica atualização na branch main do GitHub antes de carregar web_app
    msg_update = sync_from_github() if getattr(sys, "frozen", False) else "Modo desenvolvimento local (auto-update ignorado)."
    print(msg_update)

    from src.web_app import STATE, start_server

    STATE.add_log(msg_update)
    start_server(open_browser=True)
