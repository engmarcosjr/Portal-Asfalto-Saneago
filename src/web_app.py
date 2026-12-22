"""Servidor web local e API REST para a interface Portal Asfalto Saneago."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from src.google_sheets import SheetsClient
from src.lrs105_baixa import Lrs105Client
from src.qlik_sync import executar_atualizacao_6060


def _ui_path() -> str:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = os.path.join(meipass, "ui", "index.html")
        if os.path.isfile(p):
            return p
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui", "index.html")


class AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.matricula: str = ""
        self.senha: str = ""
        self.sheets = SheetsClient()
        self.job_running: bool = False
        self.job_type: str = ""
        self.job_status: str = "idle"  # idle | running | done | error
        self.job_current: int = 0
        self.job_total: int = 0
        self.job_message: str = ""
        self.job_logs: list[str] = []
        self.job_results: dict[str, dict[str, Any]] = {}  # ra -> {sucesso, mensagem, jaCadastrado}

    def add_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self.lock:
            self.job_logs.append(line)
            if len(self.job_logs) > 1000:
                self.job_logs = self.job_logs[-1000:]
        try:
            os.makedirs("logs", exist_ok=True)
            log_file = os.path.join("logs", f"portal_asfalto_{time.strftime('%Y-%m-%d')}.log")
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def set_progress(self, current: int, total: int, message: str) -> None:
        with self.lock:
            self.job_current = current
            self.job_total = total
            self.job_message = message


STATE = AppState()


def _run_baixa_job(items: list[dict[str, Any]], dry_run: bool) -> None:
    try:
        with STATE.lock:
            matricula, senha = STATE.matricula, STATE.senha
        STATE.add_log(f"Iniciando baixa LRS105 de {len(items)} RA(s) (Simulação: {'Sim' if dry_run else 'Não'})...")
        client = Lrs105Client(matricula, senha, log_cb=STATE.add_log)
        client.login()

        total = len(items)
        ok_count = 0
        err_count = 0
        for idx, item in enumerate(items, start=1):
            ra = str(item["ra"])
            linha = item["linha"]
            STATE.set_progress(idx - 1, total, f"Processando RA {ra} ({idx}/{total})...")
            try:
                res = client.dar_baixa_ra(item, dry_run=dry_run)
                if res.get("sucesso") and not dry_run:
                    try:
                        STATE.sheets.marcar_baixa_realizada(linha)
                        STATE.add_log(f"✔ RA {ra} (Linha {linha}): {res['mensagem']} | Planilha marcada 'SIM'")
                    except Exception as sheet_exc:
                        STATE.add_log(f"⚠ RA {ra} incluída no LRS105, mas erro ao marcar planilha: {sheet_exc}")
                else:
                    STATE.add_log(f"✔ RA {ra}: {res['mensagem']}")
                ok_count += 1
                with STATE.lock:
                    STATE.job_results[ra] = {"sucesso": True, "mensagem": res["mensagem"], "jaCadastrado": bool(res.get("jaCadastrado"))}
            except Exception as exc:
                err_count += 1
                STATE.add_log(f"✖ RA {ra} (Linha {linha}) erro: {exc}")
                with STATE.lock:
                    STATE.job_results[ra] = {"sucesso": False, "mensagem": str(exc)}
            STATE.set_progress(idx, total, f"Processado {idx}/{total} RAs...")
            if idx < total:
                time.sleep(0.8)

        with STATE.lock:
            STATE.job_status = "done"
            STATE.job_message = f"Concluído: {ok_count} sucesso(s), {err_count} erro(s)."
        STATE.add_log(f"=== Finalizado: {ok_count} sucesso(s), {err_count} erro(s). ===")
    except Exception as exc:
        STATE.add_log(f"ERRO CRÍTICO: {exc}")
        with STATE.lock:
            STATE.job_status = "error"
            STATE.job_message = str(exc)
    finally:
        with STATE.lock:
            STATE.job_running = False


def _run_verificar_job(items: list[dict[str, Any]]) -> None:
    try:
        with STATE.lock:
            matricula, senha = STATE.matricula, STATE.senha
        STATE.add_log(f"Verificando {len(items)} RA(s) no LRS105 (somente consulta, sem incluir)...")
        client = Lrs105Client(matricula, senha, log_cb=STATE.add_log)
        client.login()

        total = len(items)
        marcadas = 0
        pendentes = 0
        erros = 0
        for idx, item in enumerate(items, start=1):
            ra = str(item["ra"])
            linha = item["linha"]
            STATE.set_progress(idx - 1, total, f"Consultando RA {ra} ({idx}/{total})...")
            try:
                st = client.consultar_status_ra(ra)
                if st["jaBaixada"]:
                    STATE.sheets.marcar_baixa_realizada(linha)
                    marcadas += 1
                    msg = f"Já baixada ({st['situacao'] or '6180'}) → marcado SIM"
                    STATE.add_log(f"✔ RA {ra} (L{linha}): {msg}")
                    with STATE.lock:
                        STATE.job_results[ra] = {"sucesso": True, "mensagem": msg, "jaCadastrado": True}
                else:
                    pendentes += 1
                    STATE.add_log(f"• RA {ra} (L{linha}): ainda pendente ({st['situacao'] or 'sem 6180'})")
            except Exception as exc:
                erros += 1
                STATE.add_log(f"✖ RA {ra} (L{linha}) erro ao consultar: {exc}")
                with STATE.lock:
                    STATE.job_results[ra] = {"sucesso": False, "mensagem": str(exc)}
            STATE.set_progress(idx, total, f"Consultado {idx}/{total} RAs...")

        msg_fim = f"Conferência concluída: {marcadas} marcada(s) como SIM, {pendentes} ainda pendente(s), {erros} erro(s)."
        STATE.add_log(f"=== {msg_fim} ===")
        with STATE.lock:
            STATE.job_status = "done"
            STATE.job_message = msg_fim
    except Exception as exc:
        STATE.add_log(f"ERRO CRÍTICO na conferência: {exc}")
        with STATE.lock:
            STATE.job_status = "error"
            STATE.job_message = str(exc)
    finally:
        with STATE.lock:
            STATE.job_running = False


def _run_6060_job() -> None:
    try:
        with STATE.lock:
            matricula, senha = STATE.matricula, STATE.senha
        STATE.add_log("Iniciando sincronização 6060-check (Qlik + Planilha + ECO701)...")
        summary = executar_atualizacao_6060(
            matricula,
            senha,
            STATE.sheets,
            log_cb=STATE.add_log,
            progress_cb=STATE.set_progress,
        )
        msg = (
            f"Sincronização concluída! Qlik: {summary['qlik_total']} RAs | "
            f"Novas na aba: {summary['novas_adicionadas']} | ECO701 consultadas: {summary['eco701_consultadas']}."
        )
        STATE.add_log(msg)
        with STATE.lock:
            STATE.job_status = "done"
            STATE.job_message = msg
    except Exception as exc:
        STATE.add_log(f"ERRO na sincronização 6060-check: {exc}")
        with STATE.lock:
            STATE.job_status = "error"
            STATE.job_message = str(exc)
    finally:
        with STATE.lock:
            STATE.job_running = False


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass  # silencia logs HTTP no console

    def _send_json(self, code: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            try:
                with open(_ui_path(), "rb") as f:
                    raw = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if self.path == "/api/session":
            with STATE.lock:
                self._send_json(200, {"authenticated": bool(STATE.matricula), "matricula": STATE.matricula})
            return

        if self.path == "/api/pendentes":
            with STATE.lock:
                if not STATE.matricula:
                    self._send_json(401, {"error": "Não autenticado."})
                    return
            try:
                STATE.add_log("Consultando RAs pendentes na aba MEMÓRIA_BM (Google Sheets)...")
                items = STATE.sheets.obter_ras_pendentes_baixa(min_linha=5000)
                STATE.add_log(f"Planilha carregada: {len(items)} RA(s) pendente(s) encontrada(s).")
                with STATE.lock:
                    results = dict(STATE.job_results)
                for it in items:
                    if it["ra"] in results:
                        it["execResult"] = results[it["ra"]]
                self._send_json(200, {"items": items, "total": len(items)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if self.path == "/api/job-status":
            with STATE.lock:
                self._send_json(
                    200,
                    {
                        "running": STATE.job_running,
                        "type": STATE.job_type,
                        "status": STATE.job_status,
                        "current": STATE.job_current,
                        "total": STATE.job_total,
                        "message": STATE.job_message,
                        "logs": list(STATE.job_logs),
                        "results": dict(STATE.job_results),
                    },
                )
            return

        self._send_json(404, {"error": "Rota não encontrada."})

    def do_POST(self) -> None:
        if self.path == "/api/login":
            body = self._read_json()
            matricula = str(body.get("matricula") or "").strip()
            senha = str(body.get("senha") or "")
            if not matricula or not senha:
                self._send_json(400, {"error": "Informe matrícula e senha."})
                return
            try:
                client = Lrs105Client(matricula, senha)
                client.login()
                with STATE.lock:
                    STATE.matricula = matricula
                    STATE.senha = senha
                STATE.add_log(f"Sessão iniciada para a matrícula {matricula}.")
                self._send_json(200, {"ok": True, "matricula": matricula})
            except Exception as exc:
                self._send_json(401, {"error": str(exc)})
            return

        if self.path == "/api/logout":
            with STATE.lock:
                STATE.matricula = ""
                STATE.senha = ""
                STATE.job_results = {}
                STATE.job_logs = []
            self._send_json(200, {"ok": True})
            return

        if self.path == "/api/logs/clear":
            with STATE.lock:
                STATE.job_logs = []
            self._send_json(200, {"ok": True})
            return

        if self.path == "/api/baixar":
            body = self._read_json()
            with STATE.lock:
                if not STATE.matricula:
                    self._send_json(401, {"error": "Não autenticado."})
                    return
                if STATE.job_running:
                    self._send_json(409, {"error": "Já existe uma operação em andamento."})
                    return

            items = body.get("items") or []
            dry_run = bool(body.get("dryRun", False))
            if not items:
                self._send_json(400, {"error": "Nenhuma RA selecionada para baixa."})
                return

            with STATE.lock:
                STATE.job_running = True
                STATE.job_type = "baixa"
                STATE.job_status = "running"
                STATE.job_current = 0
                STATE.job_total = len(items)
                STATE.job_message = "Iniciando baixas..."

            threading.Thread(target=_run_baixa_job, args=(items, dry_run), daemon=True).start()
            self._send_json(200, {"ok": True, "total": len(items)})
            return

        if self.path == "/api/verificar-lrs105":
            body = self._read_json()
            with STATE.lock:
                if not STATE.matricula:
                    self._send_json(401, {"error": "Não autenticado."})
                    return
                if STATE.job_running:
                    self._send_json(409, {"error": "Já existe uma operação em andamento."})
                    return
            items = body.get("items") or []
            if not items:
                self._send_json(400, {"error": "Nenhuma RA para verificar."})
                return
            with STATE.lock:
                STATE.job_running = True
                STATE.job_type = "baixa"
                STATE.job_status = "running"
                STATE.job_current = 0
                STATE.job_total = len(items)
                STATE.job_message = "Conferindo RAs no LRS105..."
                STATE.job_logs = []

            threading.Thread(target=_run_verificar_job, args=(items,), daemon=True).start()
            self._send_json(200, {"ok": True, "total": len(items)})
            return

        if self.path == "/api/atualizar-6060":
            with STATE.lock:
                if not STATE.matricula:
                    self._send_json(401, {"error": "Não autenticado."})
                    return
                if STATE.job_running:
                    self._send_json(409, {"error": "Já existe uma operação em andamento."})
                    return
                STATE.job_running = True
                STATE.job_type = "6060"
                STATE.job_status = "running"
                STATE.job_current = 0
                STATE.job_total = 6
                STATE.job_message = "Iniciando sincronização 6060-check..."

            threading.Thread(target=_run_6060_job, daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"error": "Rota não encontrada."})


def _pick_port(preferred: int = 8765) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_server(open_browser: bool = True) -> None:
    port = _pick_port(8765)
    server = ThreadingHTTPServer(("127.0.0.1", port), RequestHandler)
    url = f"http://127.0.0.1:{port}"
    print(f"======================================================")
    print(f"  SANEAGO - Portal de Asfalto & Baixa de RAs (LRS105)")
    print(f"  Acesse: {url}")
    print(f"  Pressione Ctrl+C para encerrar.")
    print(f"======================================================")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
        server.shutdown()
