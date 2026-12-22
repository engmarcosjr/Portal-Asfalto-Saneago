"""Automação HTTP da tela LRS105 (Lançamento de serviços executados) no Portal Saneago."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.zk_http import (
    SessaoExpiradaError,
    ZkHttpClient,
    extract_dtid,
    initial_echoes,
    itens_da_lista,
    mensagens_erro,
    textos_messagebox,
    uuid_botao_por_label,
    uuid_by_component_id,
    valor_atribuido,
)

PRINCIPAL_PATH = "/prt/mpt/principal.zul"
LRS105_PATH = "/prt/lrs/LRS105CadastraRetornoRA.zul"

CODIGO_SERVICO = "6180"
EQUIPE = "9999"
PLACA = "GEN0010"
MINUTO_INICIAL = 7 * 60  # 07:00
MAX_TENTATIVAS_HORARIO = 120  # até 09:00
RE_CONFLITO_HORARIO = re.compile(r"hora comunica|intervalo de tempo", re.IGNORECASE)
KM_FINAL = 1
CLICK = {"pageX": 1, "pageY": 1, "which": 1, "x": 1, "y": 1}

IDS_OBRIGATORIOS = [
    "lrs105",
    "lngbxRA",
    "lstbxServicoResposta",
    "lstbxServico",
    "txtbxSituacao",
    "txtbxCodigoEquipe",
    "txtbxPlacaViatura",
    "dtbxHoraComunicacao",
    "dtbxHoraInicioExecucao",
    "dtbxHoraFinalExecucao",
    "intbxKmFinal",
    "cmbbxHoraExtra",
    "txtbxObservacao",
    "btnIncluirExecucao",
]


def hora_zk(hhmm: str) -> str:
    """Converte '07:00' de Brasília (GMT-3) para string UTC ZK 'AAAA.M.D.H.m.0.0'."""
    h, m = map(int, hhmm.split(":"))
    brt = timezone(timedelta(hours=-3))
    agora_brt = datetime.now(brt)
    dt_brt = agora_brt.replace(hour=h, minute=m, second=0, microsecond=0)
    dt_utc = dt_brt.astimezone(timezone.utc)
    return f"{dt_utc.year}.{dt_utc.month}.{dt_utc.day}.{dt_utc.hour}.{dt_utc.minute}.0.0"


def formatar_minuto(minuto: int) -> str:
    return f"{minuto // 60:02d}:{minuto % 60:02d}"


class Lrs105Client:
    """Cliente HTTP para login no Portal Saneago e baixa de RAs na tela LRS105."""

    def __init__(
        self,
        matricula: str,
        senha: str,
        base_url: str = "https://prod.saneago.com.br",
        log_cb: Callable[[str], None] | None = None,
    ) -> None:
        self.matricula = matricula.strip()
        self.senha = senha
        self.base_url = base_url.rstrip("/")
        self.referer = f"{self.base_url}{LRS105_PATH}"
        self.proximo_minuto = MINUTO_INICIAL
        self.log_cb = log_cb or (lambda msg: None)
        self.http = ZkHttpClient(base_url=self.base_url)
        self.logado = False

    def _log(self, msg: str) -> None:
        self.log_cb(msg)

    def novo_cliente(self) -> None:
        self.http = ZkHttpClient(base_url=self.base_url)
        self.logado = False

    def login(self) -> None:
        self.novo_cliente()
        page = self.http.request(PRINCIPAL_PATH)
        dtid = extract_dtid(page.text)
        u_user = uuid_by_component_id(page.text, "numeroMatricula")
        u_pass = uuid_by_component_id(page.text, "codigoSenha")
        u_btn = uuid_by_component_id(page.text, "btnEntrar")
        if not dtid or not u_user or not u_pass or not u_btn:
            raise RuntimeError("Componentes de login não localizados no Portal Saneago (verifique conexão/VPN).")

        self._log(f"Autenticando matrícula {self.matricula} no Portal Saneago...")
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
            msgs = mensagens_erro(res) + textos_messagebox(res)
            raise RuntimeError(f"Login recusado pelo portal: {' | '.join(msgs) or 'Matrícula ou senha inválida.'}")

        self.logado = True
        self._log("Login no Portal Saneago realizado com sucesso.")

    def abrir_tela(self) -> dict[str, Any]:
        if not self.logado:
            self.login()
        page = self.http.request(LRS105_PATH, headers={"Referer": f"{self.base_url}{PRINCIPAL_PATH}"})
        if not uuid_by_component_id(page.text, "lngbxRA"):
            self.login()
            page = self.http.request(LRS105_PATH, headers={"Referer": f"{self.base_url}{PRINCIPAL_PATH}"})

        html = page.text
        dtid = extract_dtid(html)
        if not dtid:
            raise RuntimeError("dtid não encontrado na tela LRS105.")

        u: dict[str, str] = {}
        for comp_id in IDS_OBRIGATORIOS:
            u[comp_id] = uuid_by_component_id(html, comp_id)
            if not u[comp_id]:
                raise RuntimeError(f"Componente '{comp_id}' não encontrado na tela LRS105 (usuário sem acesso à tela?).")

        idx_lista = html.find("id:'lstbxServicoResposta'")
        grupos = re.findall(r"\['zul\.wgt\.Groupbox',\s*'([^']+)'", html[:idx_lista]) if idx_lista > 0 else []
        u["grpPossiveis"] = grupos[-1] if grupos else ""

        idx_combo = html.find("id:'cmbbxHoraExtra'")
        item_nao = re.search(
            r"\['zul\.inp\.Comboitem',\s*'([^']+)',\{[^}]*label:'N(?:\\xC3|Ã)O'",
            html[idx_combo : idx_combo + 3000],
        ) if idx_combo >= 0 else None
        if not item_nao:
            raise RuntimeError("Item 'NÃO' do combo Hora Extra não encontrado.")
        u["itemNao"] = item_nao.group(1)

        echos = initial_echoes(html)
        if echos:
            self.http.zkau(
                dtid,
                [{"cmd": "echo", "opt": "i", "uuid": e["uuid"], "data": {"": [e["name"]]}} for e in echos],
                self.referer,
            )
        return {"dtid": dtid, "u": u}

    def _enviar(self, tela: dict[str, Any], etapa: str, events: list[dict[str, Any]], tolerar_erros: bool = False) -> str:
        res = self.http.zkau_com_echos(tela["dtid"], events, self.referer)
        erros = mensagens_erro(res)
        if erros and not tolerar_erros:
            raise RuntimeError(f"{etapa}: {' | '.join(erros)}")
        return res

    def _preencher_horas(self, tela: dict[str, Any], minuto: int) -> None:
        hhmm = formatar_minuto(minuto)
        valor = hora_zk(hhmm)
        for comp_id in ("dtbxHoraComunicacao", "dtbxHoraInicioExecucao", "dtbxHoraFinalExecucao"):
            self._enviar(
                tela,
                f"{comp_id} {hhmm}",
                [{"cmd": "onChange", "uuid": tela["u"][comp_id], "data": {"value": valor, "start": len(hhmm), "z$dateKeys": ["value"]}}],
                tolerar_erros=True,
            )

    def consultar_status_ra(self, ra: str) -> dict[str, Any]:
        """Apenas consulta a RA no LRS105 para saber se já foi executada/baixada (sem incluir)."""
        try:
            return self._consultar_status_ra(ra)
        except SessaoExpiradaError:
            self.login()
            return self._consultar_status_ra(ra)

    def _consultar_status_ra(self, ra: str) -> dict[str, Any]:
        ra_str = str(ra)
        tela = self.abrir_tela()
        u = tela["u"]
        try:
            consulta = self._enviar(
                tela,
                "consultar",
                [
                    {"cmd": "onChange", "uuid": u["lngbxRA"], "data": {"value": ra_str, "start": len(ra_str)}},
                    {"cmd": "onBlur", "uuid": u["lngbxRA"]},
                    {
                        "cmd": "onOK",
                        "uuid": u["lrs105"],
                        "data": {"reference": u["lngbxRA"], "keyCode": 13, "charCode": 0, "key": "Enter", "which": 13},
                    },
                ],
            )
            situacao = valor_atribuido(consulta, u["txtbxSituacao"]) or ""
            ja_cadastrados = itens_da_lista(consulta, u["lstbxServico"])
            tem_6180 = any(CODIGO_SERVICO in item["labels"] for item in ja_cadastrados)
            ja_baixada = bool(re.search(r"executad", situacao, re.IGNORECASE) or tem_6180)
            return {
                "ra": ra_str,
                "jaBaixada": ja_baixada,
                "situacao": situacao,
                "tem6180": tem_6180,
            }
        finally:
            self.http.rm_desktop(tela["dtid"], self.referer)

    def dar_baixa_ra(self, dados: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
        try:
            return self._dar_baixa_ra(dados, dry_run=dry_run)
        except SessaoExpiradaError:
            self._log("Sessão expirada; refazendo login e repetindo a RA...")
            self.login()
            return self._dar_baixa_ra(dados, dry_run=dry_run)

    def _dar_baixa_ra(self, dados: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        ra = str(dados["ra"])
        linha = dados.get("linha")
        observacao = dados.get("observacao") or "Medidas 0 x 0"

        tela = self.abrir_tela()
        u = tela["u"]

        try:
            consulta = self._enviar(
                tela,
                "consultar",
                [
                    {"cmd": "onChange", "uuid": u["lngbxRA"], "data": {"value": ra, "start": len(ra)}},
                    {"cmd": "onBlur", "uuid": u["lngbxRA"]},
                    {
                        "cmd": "onOK",
                        "uuid": u["lrs105"],
                        "data": {"reference": u["lngbxRA"], "keyCode": 13, "charCode": 0, "key": "Enter", "which": 13},
                    },
                ],
            )

            situacao = valor_atribuido(consulta, u["txtbxSituacao"]) or ""
            ja_cadastrados = itens_da_lista(consulta, u["lstbxServico"])
            possiveis = itens_da_lista(consulta, u["lstbxServicoResposta"])
            tem_6180 = any(CODIGO_SERVICO in item["labels"] for item in ja_cadastrados)

            if re.search(r"executad", situacao, re.IGNORECASE) or tem_6180:
                return {
                    "sucesso": True,
                    "ra": ra,
                    "linha": linha,
                    "jaCadastrado": True,
                    "mensagem": f"Já executada no sistema ({situacao or CODIGO_SERVICO})",
                }

            item_6180 = next((item for item in possiveis if CODIGO_SERVICO in item["labels"]), None)
            if not item_6180:
                codigos = ", ".join(item["labels"][0] for item in possiveis if item["labels"])
                raise RuntimeError(f"Código {CODIGO_SERVICO} não disponível (situação '{situacao}', códigos: [{codigos}]).")

            eventos_sel: list[dict[str, Any]] = []
            if u["grpPossiveis"]:
                eventos_sel.append({"cmd": "onOpen", "uuid": u["grpPossiveis"], "data": {"open": True}})
            eventos_sel.append(
                {
                    "cmd": "onSelect",
                    "uuid": u["lstbxServicoResposta"],
                    "data": {
                        "items": [item_6180["uuid"]],
                        "reference": item_6180["uuid"],
                        "clearFirst": False,
                        "selectAll": False,
                        **CLICK,
                    },
                }
            )
            sel = self._enviar(tela, "selecionar 6180", eventos_sel)
            if not re.search(rf'"_value",{CODIGO_SERVICO}\]', sel):
                raise RuntimeError(f"Servidor não confirmou a seleção do código {CODIGO_SERVICO}.")

            eq = self._enviar(
                tela,
                "equipe",
                [{"cmd": "onChange", "uuid": u["txtbxCodigoEquipe"], "data": {"value": EQUIPE, "start": len(EQUIPE)}}],
            )
            if not re.search(r'"_value","(\d+ - [^"]+)"', eq):
                raise RuntimeError(f"Equipe {EQUIPE} não validada pelo servidor.")

            self._enviar(
                tela,
                "placa",
                [{"cmd": "onChange", "uuid": u["txtbxPlacaViatura"], "data": {"value": PLACA, "start": len(PLACA)}}],
            )

            minuto = MINUTO_INICIAL if dry_run else self.proximo_minuto
            self._preencher_horas(tela, minuto)

            self._enviar(
                tela,
                "km final",
                [{"cmd": "onChange", "uuid": u["intbxKmFinal"], "data": {"value": KM_FINAL, "start": len(str(KM_FINAL))}}],
            )

            self._enviar(
                tela,
                "hora extra",
                [
                    {"cmd": "onChange", "uuid": u["cmbbxHoraExtra"], "data": {"value": "NÃO", "start": 0}},
                    {"cmd": "onSelect", "uuid": u["cmbbxHoraExtra"], "data": {"items": [u["itemNao"]], "reference": u["itemNao"]}},
                    {"cmd": "onOpen", "uuid": u["cmbbxHoraExtra"], "data": {"open": False, "value": "NÃO"}},
                ],
            )

            if dry_run:
                return {
                    "sucesso": True,
                    "dryRun": True,
                    "ra": ra,
                    "linha": linha,
                    "mensagem": "Simulação (dry-run): formulário preenchido, Incluir não acionado",
                }

            inc = ""
            for tentativa in range(1, MAX_TENTATIVAS_HORARIO + 1):
                inc = self._enviar(
                    tela,
                    f"incluir {formatar_minuto(minuto)}",
                    [
                        {"cmd": "onChange", "uuid": u["txtbxObservacao"], "data": {"value": observacao, "start": len(observacao)}},
                        {"cmd": "onClick", "uuid": u["btnIncluirExecucao"], "data": CLICK},
                    ],
                    tolerar_erros=True,
                )
                conflito = any(RE_CONFLITO_HORARIO.search(m) for m in mensagens_erro(inc))
                if not conflito:
                    break
                if tentativa >= MAX_TENTATIVAS_HORARIO or minuto + 1 >= 24 * 60:
                    raise RuntimeError(f"Sem horário livre para equipe {EQUIPE} após {tentativa} tentativas.")
                minuto += 1
                self._preencher_horas(tela, minuto)

            erros = mensagens_erro(inc)
            textos = textos_messagebox(inc)
            mensagem = " | ".join(erros + textos) or "(sem mensagem)"

            ok_btn = uuid_botao_por_label(inc, "OK")
            if ok_btn:
                self._enviar(tela, "messagebox OK", [{"cmd": "onClick", "uuid": ok_btn, "data": CLICK}], tolerar_erros=True)

            cadastrado = any(CODIGO_SERVICO in item["labels"] for item in itens_da_lista(inc, u["lstbxServico"]))
            if erros or not (re.search(r"sucesso|efetuad|inclu[ií]d", mensagem, re.IGNORECASE) or cadastrado):
                raise RuntimeError(f"Inclusão não confirmada pelo LRS105: {mensagem}")

            self.proximo_minuto = minuto + 1
            return {"sucesso": True, "ra": ra, "linha": linha, "mensagem": f"{mensagem} [{formatar_minuto(minuto)}]"}
        finally:
            self.http.rm_desktop(tela["dtid"], self.referer)
