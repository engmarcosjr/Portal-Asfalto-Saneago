"""Pipeline 6060-check integrado: Qlik Sense + Planilha + ECO701 -> aba PENDENTES-6060."""
from __future__ import annotations

import html as html_lib
import json
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.cookiejar import CookieJar
from typing import Any, Callable

import urllib3
import websocket

from src.google_sheets import SheetsClient, TAB_PENDENTES, TABS_REGISTRO
from src.zk_http import (
    SessaoExpiradaError,
    ZkHttpClient,
    extract_dtid,
    initial_echoes,
    uuid_by_component_id,
    uuid_dentro_de,
    valores_por_uuid,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

QLIK_HOST = "https://qsense.saneago.com.br"
QLIK_APP_ID = "8eeb8a3d-6c8f-47a9-b2dc-589181f6e2d2"
QLIK_TARGET_PATH = f"/sense/app/{QLIK_APP_ID}/sheet/b3ac029d-2029-4101-a900-d83b3a33480f/state/analysis"
QLIK_ENGINE_URL = "wss://qsense.saneago.com.br/app/engineData"
LOGIN_PAGE_TITLE = "<title>Qlik Sense login page</title>"
ENGINE_HANDLE = -1

FILTER_CITY = "ANAPOLIS"
FILTER_YEAR = "2026"
FILTER_CODES = "6060,6067"
START_ROW = 10

PRINCIPAL_PATH = "/prt/mpt/principal.zul"
ECO701_PATH = "/prt/eco/ECO701RegistroAtendimento.zul"
CLICK = {"pageX": 0, "pageY": 0, "which": 1, "x": 0, "y": 0}


def _match_key(value: str) -> str:
    norm = unicodedata.normalize("NFKD", value or "")
    ascii_only = norm.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", ascii_only.lower())


def _qlik_text(cell: dict[str, Any]) -> str:
    text = str(cell.get("qText") or "").strip()
    if text:
        return text
    return "" if cell.get("qIsNull") else str(cell.get("qNum", "")).strip()


def _coerce_issue_date(value: str) -> str:
    value = value.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value[:10], fmt).strftime("%d/%m/%Y")
        except ValueError:
            pass
    try:
        serial = float(value)
    except ValueError:
        return value
    return (date(1899, 12, 30) + timedelta(days=int(serial))).strftime("%d/%m/%Y")


class QlikHttpSession:
    def __init__(self, username: str, password: str) -> None:
        self.username = username if "\\" in username else f"SMB\\{username}"
        self.password = password
        self.cookie_jar = CookieJar()
        ssl_context = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),  # bypass proxy corporativo para intranet
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            urllib.request.HTTPSHandler(context=ssl_context),
        )
        self.opener.addheaders = [("User-Agent", "SaneagoAsfalto/1.0"), ("Accept", "*/*")]

    def _request(self, url: str, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, str, str]:
        req = urllib.request.Request(url=url, data=data, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.getcode(), resp.geturl(), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.geturl(), exc.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Falha ao acessar Qlik: {getattr(exc, 'reason', exc)}") from exc

    def login(self) -> None:
        target = urllib.parse.urljoin(QLIK_HOST + "/", QLIK_TARGET_PATH.lstrip("/"))
        status, initial_url, text = self._request(target)
        is_login = LOGIN_PAGE_TITLE.lower() in text.lower() and 'id="login-form"' in text
        if not is_login and status < 400:
            return
        if not is_login:
            raise RuntimeError(f"Falha ao abrir Qlik Sense: HTTP {status}")

        payload = urllib.parse.urlencode({"username": self.username, "pwd": self.password}).encode("utf-8")
        status, post_url, post_text = self._request(
            initial_url,
            method="POST",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        m = re.search(r'<p[^>]*class="[^"]*error[^"]*"[^>]*>(.*?)</p>', post_text, re.IGNORECASE | re.DOTALL)
        if m:
            err = html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip()
            if err:
                raise RuntimeError(f"Login Qlik recusado: {err}")
        if status >= 400 or (LOGIN_PAGE_TITLE.lower() in post_text.lower() and post_url == initial_url):
            raise RuntimeError("Login Qlik falhou: verifique matrícula e senha.")

    def cookie_header(self) -> str:
        return "; ".join(f"{c.name}={c.value}" for c in self.cookie_jar)


class QlikEngineSession:
    def __init__(self, http_session: QlikHttpSession) -> None:
        self._req_id = 0
        self.ws = websocket.create_connection(
            QLIK_ENGINE_URL,
            timeout=30,
            header=[f"Cookie: {http_session.cookie_header()}"],
            origin=QLIK_HOST,
            sslopt={"cert_reqs": ssl.CERT_NONE},
        )
        self.ws.settimeout(0.5)
        try:
            self.ws.recv()
        except Exception:
            pass
        self.ws.settimeout(30)

    def rpc(self, handle: int, method: str, params: list[Any] | None = None) -> dict[str, Any]:
        self._req_id += 1
        rid = self._req_id
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "handle": handle, "method": method, "params": params or []}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                raise RuntimeError(f"Qlik RPC {method} erro: {msg['error']}")
            return msg.get("result", {})

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _field_map(engine: QlikEngineSession, ah: int) -> dict[str, str]:
    d = {"qInfo": {"qType": "f"}, "qFieldListDef": {"qShowSystem": False, "qShowSemantic": True, "qShowSrcTables": True}}
    h = engine.rpc(ah, "CreateSessionObject", [d])["qReturn"]["qHandle"]
    items = engine.rpc(h, "GetLayout")["qLayout"].get("qFieldList", {}).get("qItems", [])
    return {_match_key(i["qName"]): i["qName"] for i in items if i.get("qName")}


def _resolve(fm: dict[str, str], *cands: str) -> str:
    for c in cands:
        if _match_key(c) in fm:
            return fm[_match_key(c)]
    raise RuntimeError(f"Campo não encontrado no Qlik: {cands}")


class Eco701Client:
    """Consulta endereço e nº de conta na tela ECO701 via HTTP direto."""

    def __init__(self, matricula: str, senha: str, base_url: str = "https://prod.saneago.com.br") -> None:
        self.matricula = matricula.strip()
        self.senha = senha
        self.base_url = base_url.rstrip("/")
        self.http = ZkHttpClient(base_url=self.base_url)

    def login(self) -> None:
        self.http = ZkHttpClient(base_url=self.base_url)
        page = self.http.request(PRINCIPAL_PATH)
        dtid = extract_dtid(page.text)
        u_user = uuid_by_component_id(page.text, "numeroMatricula")
        u_pass = uuid_by_component_id(page.text, "codigoSenha")
        u_btn = uuid_by_component_id(page.text, "btnEntrar")
        if not dtid or not u_user or not u_pass or not u_btn:
            raise RuntimeError("Componentes de login não encontrados para ECO701.")
        try:
            res = self.http.zkau(
                dtid,
                [
                    {"cmd": "onChange", "uuid": u_user, "data": {"value": self.matricula, "start": len(self.matricula)}},
                    {"cmd": "onChange", "uuid": u_pass, "data": {"value": self.senha, "start": len(self.senha)}},
                    {"cmd": "onClick", "uuid": u_btn, "data": CLICK},
                ],
                f"{self.base_url}{PRINCIPAL_PATH}",
            )
        except SessaoExpiradaError:
            res = '"redirect"'
        if '"redirect"' not in res:
            raise RuntimeError("Login ECO701 falhou.")

    def consultar(self, ra: str) -> dict[str, Any]:
        referer = f"{self.base_url}{ECO701_PATH}"
        page = self.http.request(ECO701_PATH, headers={"Referer": f"{self.base_url}{PRINCIPAL_PATH}"})
        html = page.text
        dtid = extract_dtid(html)
        ra_input = uuid_by_component_id(html, "lngbxNumeroRa")
        btn = uuid_by_component_id(html, "btnConsultar")
        if not dtid or not ra_input or not btn:
            raise SessaoExpiradaError("Tela ECO701 sem componentes de consulta.")

        echos = initial_echoes(html)
        if echos:
            self.http.zkau(dtid, [{"cmd": "echo", "opt": "i", "uuid": e["uuid"], "data": {"": [e["name"]]}} for e in echos], referer)

        try:
            texto = self.http.zkau_com_echos(
                dtid,
                [
                    {"cmd": "onChange", "uuid": ra_input, "data": {"value": str(ra), "start": len(str(ra))}},
                    {"cmd": "onClick", "uuid": btn, "data": CLICK},
                ],
                referer,
            )
            if re.search(r"RA informado n(?:\\xE3|ã)o est(?:\\xE1|á) cadastrado", texto, re.IGNORECASE):
                return {"naoCadastrado": True}

            vals = valores_por_uuid(texto)
            por_id = lambda cid: vals.get(uuid_by_component_id(html, cid), "")
            dentro = lambda cid, cls: vals.get(uuid_dentro_de(html, cid, cls), "")
            return {
                "conta": por_id("intbxNumeroConta"),
                "dv": por_id("intbxDigitoConta"),
                "situacao": dentro("cellSituacaoRA", "Textbox"),
                "logradouro": dentro("pesquisaLogradouro", "Bandbox"),
                "numero": por_id("txtbxNumeroLogradouro"),
                "quadra": por_id("txtbxQuadraLogradouro"),
                "lote": por_id("txtbxLoteLogradouro"),
                "nValores": len(vals),
            }
        finally:
            self.http.rm_desktop(dtid, referer)

    def consultar_com_retry(self, ra: str, tentativas: int = 3) -> dict[str, Any]:
        ultimo: Exception | None = None
        for i in range(1, tentativas + 1):
            try:
                d = self.consultar(ra)
                if d.get("naoCadastrado") or d.get("nValores", 0) > 0:
                    return d
                ultimo = RuntimeError("consulta sem valores")
            except Exception as exc:
                ultimo = exc
                if isinstance(exc, SessaoExpiradaError):
                    self.login()
            time.sleep(1.2 * i)
        raise ultimo or RuntimeError("Falha desconhecida no ECO701")


def executar_atualizacao_6060(
    matricula: str,
    senha: str,
    sheets: SheetsClient,
    log_cb: Callable[[str], None] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Executa o fluxo completo do 6060-check e atualiza a aba PENDENTES-6060."""
    log = log_cb or (lambda m: None)
    prog = progress_cb or (lambda c, t, m: None)

    def norm(s: Any) -> str:
        return re.sub(r"\D", "", str(s or ""))

    prog(1, 6, "Conectando ao Qlik Sense...")
    log(f"Autenticando no Qlik Sense como SMB\\{matricula}...")
    qhttp = QlikHttpSession(matricula, senha)
    qhttp.login()
    engine = QlikEngineSession(qhttp)
    qlik_ras: dict[str, dict[str, str]] = {}
    xy_map: dict[str, tuple[str, str]] = {}
    try:
        ah = engine.rpc(ENGINE_HANDLE, "OpenDoc", [QLIK_APP_ID])["qReturn"]["qHandle"]
        engine.rpc(ah, "ClearAll")
        fm = _field_map(engine, ah)

        f_city = _resolve(fm, "Cidade")
        f_year = _resolve(fm, "Ano Emissao", "Ano Emissão")
        f_code = _resolve(fm, "Codigo do Servico Solicitado", "Código do Serviço Solicitado")
        f_ra = _resolve(fm, "RA")
        f_orig = _resolve(fm, "RA de Corte Original")
        f_date = _resolve(fm, "Data da Emissao", "Data da Emissão")
        f_bairro = _resolve(fm, "Bairro")
        f_sit = _resolve(fm, "Situacao Atendimento", "Situação Atendimento")

        setexpr = f"{{<[{f_city}]={{'{FILTER_CITY}'}}, [{f_year}]={{{FILTER_YEAR}}}, [{f_code}]={{{FILTER_CODES}}}>}}"
        measure = f"Count({setexpr} distinct [%ChaveRA_SEQ_CODServ])"

        dims = [f_ra, f_orig, f_city, f_date, f_bairro, f_sit]
        obj = {
            "qInfo": {"qType": "6060-enrich"},
            "qHyperCubeDef": {
                "qDimensions": [{"qDef": {"qFieldDefs": [f]}} for f in dims],
                "qMeasures": [{"qDef": {"qDef": measure}}],
                "qInitialDataFetch": [],
                "qSuppressZero": True,
                "qSuppressMissing": True,
            },
        }
        oh = engine.rpc(ah, "CreateSessionObject", [obj])["qReturn"]["qHandle"]
        hc = engine.rpc(oh, "GetLayout")["qLayout"]["qHyperCube"]
        width, height = int(hc["qSize"]["qcx"]), int(hc["qSize"]["qcy"])
        ph = max(1, min(1000, 10000 // max(width, 1)))
        for top in range(0, height, ph):
            page = {"qTop": top, "qLeft": 0, "qWidth": width, "qHeight": min(ph, height - top)}
            data = engine.rpc(oh, "GetHyperCubeData", ["/qHyperCubeDef", [page]])
            for m in data.get("qDataPages", [{}])[0].get("qMatrix", []):
                v = [_qlik_text(c) for c in m]
                if len(v) >= 6 and norm(v[0]):
                    qlik_ras[norm(v[0])] = {
                        "RA": v[0],
                        "RA_Origem": v[1],
                        "Municipio": v[2],
                        "DataEmissao": _coerce_issue_date(v[3]),
                        "Bairro": v[4],
                        "Situacao": v[5],
                    }
        log(f"Qlik: {len(qlik_ras)} RAs 6060/6067 (Anápolis/2026) extraídas.")

        prog(2, 6, "Extraindo dimensões X/Y do Qlik...")
        f_compr = _resolve(fm, "COMPR_CORTE_RUA")
        f_larg = _resolve(fm, "LARG_CORTE_RUA")
        obj_xy = {
            "qInfo": {"qType": "xy"},
            "qHyperCubeDef": {
                "qDimensions": [{"qDef": {"qFieldDefs": [f]}} for f in [f_ra, f_compr, f_larg]],
                "qMeasures": [{"qDef": {"qDef": measure}}],
                "qInitialDataFetch": [],
                "qSuppressZero": True,
                "qSuppressMissing": True,
            },
        }
        oh_xy = engine.rpc(ah, "CreateSessionObject", [obj_xy])["qReturn"]["qHandle"]
        hc_xy = engine.rpc(oh_xy, "GetLayout")["qLayout"]["qHyperCube"]
        w_xy, h_xy = int(hc_xy["qSize"]["qcx"]), int(hc_xy["qSize"]["qcy"])
        ph_xy = max(1, min(1000, 10000 // max(w_xy, 1)))
        for top in range(0, h_xy, ph_xy):
            page = {"qTop": top, "qLeft": 0, "qWidth": w_xy, "qHeight": min(ph_xy, h_xy - top)}
            data = engine.rpc(oh_xy, "GetHyperCubeData", ["/qHyperCubeDef", [page]])
            for m in data.get("qDataPages", [{}])[0].get("qMatrix", []):
                v = [_qlik_text(c) for c in m]
                if v and norm(v[0]):
                    xy_map[norm(v[0])] = (v[1], v[2])
    finally:
        engine.close()

    prog(3, 6, "Comparando com RAs já cadastradas na planilha...")
    ranges = [
        f"'{TABS_REGISTRO[0]}'!C{START_ROW}:D",  # MEMÓRIA_BM (coluna P inserida em A)
        f"'{TABS_REGISTRO[1]}'!B{START_ROW}:C",  # PENDENTES-6060
        f"'{TABS_REGISTRO[2]}'!B{START_ROW}:C",  # MEMÓRIA_BM2
        "'Prioridades'!A1:A",
    ]
    batches = sheets.batch_get_values(ranges)
    sheet_all: set[str] = set()
    for vr in batches:
        for row in vr:
            for cell in row:
                if cell:
                    n = norm(cell)
                    if 6 <= len(n) <= 13:
                        sheet_all.add(n)

    missing = set(qlik_ras.keys()) - sheet_all
    log(f"Comparação: {len(qlik_ras)} Qlik | {len(sheet_all)} Planilha | {len(missing)} faltantes.")

    def dkey(ra_key: str) -> tuple[str, str, str, str]:
        try:
            dd, mm, yy = qlik_ras[ra_key]["DataEmissao"].split("/")
            return (yy, mm, dd, ra_key)
        except Exception:
            return ("9999", "99", "99", ra_key)

    novos_keys = sorted(missing, key=dkey)

    prog(4, 6, "Atualizando aba PENDENTES-6060...")
    col_b = sheets.get_values(f"'{TAB_PENDENTES}'!B{START_ROW}:B")
    existentes_pend = {norm(r[0]) for r in col_b if r and norm(r[0])}
    last_offset = -1
    for i, r in enumerate(col_b):
        if r and norm(r[0]):
            last_offset = i
    append_row = START_ROW + last_offset + 1

    para_inserir = [qlik_ras[k] for k in novos_keys if k not in existentes_pend]
    if para_inserir:
        values = [
            ["", r["RA"], r["RA_Origem"] or "", "ANAPOLIS", "ANAPOLIS", r["DataEmissao"], r["Bairro"] or "", "", "", "", ""]
            for r in para_inserir
        ]
        end_row = append_row + len(values) - 1
        sheets.update_values(f"'{TAB_PENDENTES}'!A{append_row}:K{end_row}", values)
        log(f"Acrescentadas {len(para_inserir)} novas RAs em '{TAB_PENDENTES}' (linhas {append_row}..{end_row}).")
    else:
        log(f"Nenhuma nova RA para acrescentar em '{TAB_PENDENTES}'.")

    prog(5, 6, "Consultando ECO701 para RAs sem endereço/conta...")
    tab_ak = sheets.get_values(f"'{TAB_PENDENTES}'!A{START_ROW}:K")
    ras_para_eco: list[tuple[int, str]] = []
    for i, row in enumerate(tab_ak):
        ra_val = norm(row[1] if len(row) > 1 else "")
        conta_val = (row[0] if len(row) > 0 else "").strip()
        logr_val = (row[7] if len(row) > 7 else "").strip()
        if ra_val and (not conta_val or not logr_val):
            ras_para_eco.append((START_ROW + i, ra_val))

    eco_updates: list[dict[str, Any]] = []
    if ras_para_eco:
        log(f"Consultando {len(ras_para_eco)} RA(s) no ECO701...")
        eco = Eco701Client(matricula, senha)
        eco.login()
        for idx_e, (row_num, ra_val) in enumerate(ras_para_eco, start=1):
            try:
                d = eco.consultar_com_retry(ra_val)
                if not d.get("naoCadastrado"):
                    numero = "" if d.get("numero") in (None, "", ".") else d["numero"]
                    eco_updates.append({"range": f"'{TAB_PENDENTES}'!A{row_num}", "values": [[d.get("conta") or ""]]})
                    eco_updates.append(
                        {
                            "range": f"'{TAB_PENDENTES}'!H{row_num}:K{row_num}",
                            "values": [[d.get("logradouro") or "", numero, d.get("quadra") or "", d.get("lote") or ""]],
                        }
                    )
                    log(f"[ECO701 {idx_e}/{len(ras_para_eco)}] RA {ra_val}: {d.get('logradouro') or '(sem logradouro)'}")
            except Exception as exc:
                log(f"[ECO701 {idx_e}/{len(ras_para_eco)}] RA {ra_val} falhou: {exc}")
        if eco_updates:
            sheets.batch_update_values(eco_updates)
            log(f"ECO701: {len(eco_updates) // 2} linhas atualizadas.")

    prog(6, 6, "Atualizando dimensões X/Y na aba PENDENTES-6060...")
    col_b_final = sheets.get_values(f"'{TAB_PENDENTES}'!B{START_ROW}:B")
    last_idx = max((i for i, r in enumerate(col_b_final) if r and norm(r[0])), default=-1)
    if last_idx >= 0:
        xy_vals = []
        for i in range(last_idx + 1):
            ra_val = norm(col_b_final[i][0] if col_b_final[i] else "")
            if ra_val and ra_val in xy_map:
                xy_vals.append([xy_map[ra_val][0], xy_map[ra_val][1]])
            else:
                xy_vals.append(["", ""])
        sheets.update_values(f"'{TAB_PENDENTES}'!X{START_ROW}:Y{START_ROW + len(xy_vals) - 1}", xy_vals)
        log("Colunas X:Y atualizadas com sucesso.")

    return {
        "qlik_total": len(qlik_ras),
        "novas_adicionadas": len(para_inserir),
        "eco701_consultadas": len(ras_para_eco),
    }
