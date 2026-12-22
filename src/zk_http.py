"""Cliente HTTP e parser para telas ZK do Portal Saneago (/prt/zkau)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class SessaoExpiradaError(RuntimeError):
    """Sessão ZK expirada ou redirecionada para o login."""


def decode_zk_text(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\\x([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"\\u([0-9A-Fa-f]{4})", lambda m: chr(int(m.group(1), 16)), s)
    s = (
        s.replace("\\r", "\r")
        .replace("\\n", "\n")
        .replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )
    return s


def extract_dtid(html: str) -> str:
    m = re.search(r"dt:'((?:[^'\\]|\\.)+)'", html or "")
    if m:
        return decode_zk_text(m.group(1))
    decoded = decode_zk_text(html or "")
    m2 = re.search(r"z_[A-Za-z0-9_-]{10,}", decoded)
    return m2.group(0) if m2 else ""


def uuid_by_component_id(text: str, comp_id: str) -> str:
    pattern = r"\['zul\.[^']+',\s*'([^']+)',\{[^\n]*?id:'" + re.escape(comp_id) + r"'"
    m = re.search(pattern, text or "")
    return m.group(1) if m else ""


def initial_echoes(html: str) -> list[dict[str, str]]:
    out = []
    for m in re.finditer(r"echo2','\[\{\$u:\\'([^'\\]+)\\'\},\"([^\"]+)\"\]'", html or ""):
        out.append({"uuid": m.group(1), "name": m.group(2)})
    return out


def echos_pendentes(text: str) -> list[dict[str, str]]:
    vistos: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for m in re.finditer(r'"echo2",\[\{\$u:\'([^\']+)\'\},"([^"]+)"', text or ""):
        key = (m.group(1), m.group(2))
        if key in vistos:
            continue
        vistos.add(key)
        out.append({"uuid": key[0], "name": key[1]})
    return out


def valor_atribuido(text: str, uuid: str) -> str | None:
    pattern = (
        r"\[\{\$u:'"
        + re.escape(uuid)
        + r"'\},\"_value\",(\"(?:[^\"\\]|\\.)*\"|[^\]]+)\]"
    )
    ultimo = None
    for m in re.finditer(pattern, text or ""):
        ultimo = m.group(1)
    if ultimo is None:
        return None
    if ultimo.startswith('"'):
        return decode_zk_text(ultimo[1:-1])
    return ultimo.strip()


def valores_por_uuid(text: str) -> dict[str, str]:
    mapa: dict[str, str] = {}
    pattern = r'\["setAttr",\[\{\$u:\'([^\']+)\'\},"_value",("(?:[^"\\]|\\.)*"|[^\]]+)\]\]'
    for m in re.finditer(pattern, text or ""):
        raw = m.group(2)
        v = decode_zk_text(raw[1:-1]) if raw.startswith('"') else raw.strip()
        mapa[m.group(1)] = "" if v == "null" else str(v).strip()
    return mapa


def uuid_dentro_de(html: str, id_container: str, classe: str) -> str:
    idx = (html or "").find(f"id:'{id_container}'")
    if idx < 0:
        return ""
    trecho = html[idx : idx + 4000]
    m = re.search(rf"\['zul\.inp\.{re.escape(classe)}',\s*'([^']+)'", trecho)
    return m.group(1) if m else ""


def mensagens_erro(text: str) -> list[str]:
    msgs: list[str] = []
    for m in re.finditer(r'\["wrongValue",\[\{\$u:\'[^\']+\'\},"((?:[^"\\]|\\.)*)"\]\]', text or ""):
        msgs.append(decode_zk_text(m.group(1)))
    for m in re.finditer(r'\["alert",\["((?:[^"\\]|\\.)*)"', text or ""):
        msgs.append(decode_zk_text(m.group(1)))
    return msgs


def itens_da_lista(text: str, listbox_uuid: str) -> list[dict[str, Any]]:
    t = text or ""
    itens: list[dict[str, Any]] = []
    marcador = f'["addChd",["{listbox_uuid}",'
    pos = t.find(marcador)
    while pos != -1:
        fim = t.find('["addChd",', pos + len(marcador))
        trecho = t[pos:] if fim == -1 else t[pos:fim]
        partes = re.split(r"\['zul\.sel\.Listitem',\s*'", trecho)[1:]
        for parte in partes:
            uuid = parte[: parte.find("'")]
            labels = [decode_zk_text(m.group(1)).strip() for m in re.finditer(r"label:'((?:[^'\\]|\\.)*)'", parte)]
            itens.append({"uuid": uuid, "labels": labels})
        pos = t.find(marcador, pos + len(marcador))
    return itens


def textos_messagebox(text: str) -> list[str]:
    t = text or ""
    textos: list[str] = []
    for m in re.finditer(r"'zul\.wnd\.Window',\s*'[^']+',\{[^\n]*z-messagebox-window", t):
        fim = t.find('],["', m.start())
        janela = t[m.start() :] if fim == -1 else t[m.start() : fim]
        for v in re.finditer(r"\bvalue:'((?:[^'\\]|\\.)*)'", janela):
            txt = re.sub(r"\s+", " ", decode_zk_text(v.group(1))).strip()
            if txt:
                textos.append(txt)
    return textos


def uuid_botao_por_label(text: str, label: str) -> str:
    pattern = r"\['zul\.wgt\.Button',\s*'([^']+)',\{[^}]*?label:'" + re.escape(label) + r"'"
    m = re.search(pattern, text or "", re.IGNORECASE)
    return m.group(1) if m else ""


@dataclass
class HttpResp:
    status: int
    text: str
    url: str


class ZkHttpClient:
    """Cliente HTTP com sessão persistente e bypass de proxy corporativo para intranet."""

    def __init__(self, base_url: str = "https://prod.saneago.com.br", timeout_s: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.zk_sid = 1
        self.session = requests.Session()
        self.session.trust_env = False  # bypassa proxy corporativo para alvos internos
        self.session.verify = False
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Language": "pt-BR",
        })

    def url(self, path: str) -> str:
        return path if path.startswith("http") else urljoin(self.base_url + "/", path.lstrip("/"))

    def request(self, path: str, method: str = "GET", headers: dict[str, str] | None = None, data: Any = None) -> HttpResp:
        resp = self.session.request(
            method=method,
            url=self.url(path),
            headers=headers or {},
            data=data,
            timeout=self.timeout_s,
            allow_redirects=(method == "GET"),
        )
        ctype = resp.headers.get("content-type", "")
        if re.search(r"charset=(iso-8859-1|latin1|windows-1252)", ctype, re.IGNORECASE):
            text = resp.content.decode("latin1", errors="replace")
        else:
            text = resp.content.decode("utf-8", errors="replace")
        return HttpResp(status=resp.status_code, text=text, url=resp.url)

    def zkau(self, dtid: str, events: list[dict[str, Any]], referer: str) -> str:
        payload: dict[str, str] = {"dtid": dtid}
        for i, ev in enumerate(events):
            payload[f"cmd_{i}"] = ev["cmd"]
            if "opt" in ev and ev["opt"] is not None:
                payload[f"opt_{i}"] = str(ev["opt"])
            if ev.get("uuid"):
                payload[f"uuid_{i}"] = ev["uuid"]
            if "data" in ev and ev["data"] is not None:
                payload[f"data_{i}"] = json.dumps(ev["data"], ensure_ascii=False)

        res = self.request(
            "/prt/zkau",
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": referer,
                "zk-sid": str(self.zk_sid),
            },
            data=payload,
        )
        self.zk_sid += 1

        if res.status != 200:
            raise RuntimeError(f"POST /zkau retornou HTTP {res.status}: {res.text[:200]}")
        if re.search(r'"redirect",\[\s*"[^"]*(principal|login)[^"]*"', res.text, re.IGNORECASE) or re.search(
            r"Desktop.*(not found|timeout)", res.text, re.IGNORECASE
        ):
            raise SessaoExpiradaError("Sessão ZK expirada (redirect para o portal).")
        return res.text

    def zkau_com_echos(self, dtid: str, events: list[dict[str, Any]], referer: str, max_rodadas: int = 5) -> str:
        texto = self.zkau(dtid, events, referer)
        acumulado = [texto]
        for _ in range(max_rodadas):
            echos = echos_pendentes(texto)
            if not echos:
                break
            texto = self.zkau(
                dtid,
                [{"cmd": "echo", "opt": "i", "uuid": e["uuid"], "data": {"": [e["name"]]}} for e in echos],
                referer,
            )
            acumulado.append(texto)
        return "\n".join(acumulado)

    def rm_desktop(self, dtid: str, referer: str) -> None:
        try:
            self.zkau(dtid, [{"cmd": "rmDesktop", "opt": "i"}], referer)
        except Exception:
            pass
