"""Cliente Google Sheets API v4 com JWT RS256 (sem dependências pesadas)."""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from typing import Any

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

SPREADSHEET_ID = os.environ.get("ASFALTO_SHEET_ID", "1piuXH0G1eqwARKAUCW9iw94Z0-Z7MeRBp_bEYiSTr0M")
TAB_MEMORIA = "MEMÓRIA_BM"
TAB_PENDENTES = "PENDENTES-6060"
TABS_REGISTRO = ["MEMÓRIA_BM", "PENDENTES-6060", "MEMÓRIA_BM2"]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_service_account() -> dict[str, Any]:
    # 1. Credencial embutida no executável (gerada no build quando disponível)
    try:
        from src.sheets_cred_embedded import EMBEDDED_SA_KEY  # type: ignore

        if isinstance(EMBEDDED_SA_KEY, dict) and EMBEDDED_SA_KEY.get("private_key"):
            return EMBEDDED_SA_KEY
    except ImportError:
        pass

    # 2. Caminhos externos (variável de ambiente, pasta local ou _MEIPASS do PyInstaller)
    meipass = getattr(sys, "_MEIPASS", None)
    candidates = [
        os.environ.get("SHEETS_KEYFILE"),
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
        os.path.join(os.getcwd(), "credentials", "sheets_key.json"),
        os.path.join(os.getcwd(), "sheets_key.json"),
        os.path.join(meipass, "credentials", "sheets_key.json") if meipass else None,
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

    raise FileNotFoundError(
        "Credencial do Google Sheets não encontrada. Coloque o arquivo JSON em credentials/sheets_key.json "
        "ou defina SHEETS_KEYFILE."
    )


class SheetsClient:
    """Cliente autenticado via Service Account para leitura e escrita na planilha de Asfalto."""

    def __init__(self, spreadsheet_id: str = SPREADSHEET_ID) -> None:
        self.spreadsheet_id = spreadsheet_id
        self._token: str | None = None
        self._token_exp: float = 0.0
        self._session = requests.Session()  # usa proxy do ambiente se necessário para googleapis.com

    def get_token(self, scope: str = "https://www.googleapis.com/auth/spreadsheets") -> str:
        now = time.time()
        if self._token and now < self._token_exp - 60:
            return self._token

        cred = _load_service_account()
        iat = int(now)
        exp = iat + 3600
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
        claim = _b64url(
            json.dumps(
                {
                    "iss": cred["client_email"],
                    "scope": scope,
                    "aud": "https://oauth2.googleapis.com/token",
                    "exp": exp,
                    "iat": iat,
                }
            ).encode("utf-8")
        )
        unsigned = f"{header}.{claim}".encode("ascii")

        private_key = serialization.load_pem_private_key(
            cred["private_key"].encode("utf-8"),
            password=None,
        )
        sig = private_key.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
        assertion = f"{header}.{claim}.{_b64url(sig)}"

        resp = self._session.post(
            "https://oauth2.googleapis.com/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Erro ao obter token Google: {resp.status_code} {resp.text}")
        data = resp.json()
        self._token = data["access_token"]
        self._token_exp = now + int(data.get("expires_in", 3600))
        return self._token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.get_token()}"}

    def get_values(self, range_a1: str) -> list[list[Any]]:
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}/values/{requests.utils.quote(range_a1, safe='!:')}"
        resp = self._session.get(url, headers=self._headers(), timeout=45)
        if not resp.ok:
            raise RuntimeError(f"Sheets GET {range_a1} erro {resp.status_code}: {resp.text}")
        return resp.json().get("values", [])

    def batch_get_values(self, ranges: list[str]) -> list[list[list[Any]]]:
        params = [("ranges", r) for r in ranges]
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}/values:batchGet"
        resp = self._session.get(url, params=params, headers=self._headers(), timeout=45)
        if not resp.ok:
            raise RuntimeError(f"Sheets batchGet erro {resp.status_code}: {resp.text}")
        return [vr.get("values", []) for vr in resp.json().get("valueRanges", [])]

    def update_values(self, range_a1: str, values: list[list[Any]]) -> dict[str, Any]:
        url = (
            f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}/values/"
            f"{requests.utils.quote(range_a1, safe='!:')}?valueInputOption=USER_ENTERED"
        )
        body = {"range": range_a1, "majorDimension": "ROWS", "values": values}
        for attempt in range(4):
            resp = self._session.put(url, headers=self._headers(), json=body, timeout=45)
            if resp.status_code == 429 and attempt < 3:
                time.sleep(15 * (attempt + 1))
                continue
            if not resp.ok:
                raise RuntimeError(f"Sheets PUT {range_a1} erro {resp.status_code}: {resp.text}")
            return resp.json()
        raise RuntimeError(f"Sheets PUT {range_a1} erro 429 após retentativas.")

    def batch_update_values(self, data_items: list[dict[str, Any]]) -> dict[str, Any]:
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}/values:batchUpdate"
        body = {"valueInputOption": "USER_ENTERED", "data": data_items}
        for attempt in range(4):
            resp = self._session.post(url, headers=self._headers(), json=body, timeout=45)
            if resp.status_code == 429 and attempt < 3:
                time.sleep(15 * (attempt + 1))
                continue
            if not resp.ok:
                raise RuntimeError(f"Sheets batchUpdate erro {resp.status_code}: {resp.text}")
            return resp.json()
        raise RuntimeError("Sheets batchUpdate erro 429 após retentativas.")

    def _col_letter(self, idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    def _memoria_col_map(self, rows: list[list[Any]]) -> dict[str, int]:
        """Resolve índices de colunas pela linha 9 da MEMÓRIA_BM (suporta inserção de colunas)."""
        header = rows[8] if len(rows) > 8 else []
        norm_h = [str(c).strip().lower() for c in header]

        def find(substr: str, fallback: int) -> int:
            for i, h in enumerate(norm_h):
                if substr in h:
                    return i
            return fallback

        return {
            "ra": find("ra do corte", 2),
            "bairro": find("bairro", 7),
            "logradouro": find("logradouro", 8),
            "dim1": find("dimem", 12) if any("dimem" in h for h in norm_h) else find("dimens", 12),
            "dim2": next((i for i, h in enumerate(norm_h) if "dimem" in h or "dimens" in h), 12) + 1
            if not any(("dimem" in h or "dimens" in h) and "2" in h for h in norm_h)
            else next(i for i, h in enumerate(norm_h) if ("dimem" in h or "dimens" in h) and "2" in h),
            "data_exec": find("data de execu", 19),
            "bm": find("bm", 23),
            "laudo": find("laudo 701", 30),
        }

    def obter_ras_pendentes_baixa(self, min_linha: int = 5000) -> list[dict[str, Any]]:
        """Retorna RAs da MEMÓRIA_BM com Data de Execução preenchida e LAUDO 701 / 105 em branco."""
        rows = self.get_values(f"'{TAB_MEMORIA}'!A:AF")
        cm = self._memoria_col_map(rows)
        self._laudo_col_letter = self._col_letter(cm["laudo"])

        pendentes: list[dict[str, Any]] = []
        for idx in range(9, len(rows)):
            linha = idx + 1
            if linha < min_linha:
                continue
            row = rows[idx]
            get = lambda k: (row[cm[k]] if len(row) > cm[k] else "").strip()
            ra = "".join(c for c in get("ra") if c.isdigit())
            data_exec = get("data_exec")
            laudo701 = get("laudo").upper()
            dim1 = get("dim1") or "0"
            dim2 = get("dim2") or "0"
            bm = get("bm")
            logradouro = get("logradouro")
            bairro = get("bairro")
            if ra and data_exec and not laudo701:
                pendentes.append(
                    {
                        "linha": linha,
                        "ra": ra,
                        "bm": bm,
                        "dataExec": data_exec,
                        "dim1": dim1,
                        "dim2": dim2,
                        "bairro": bairro,
                        "logradouro": logradouro,
                        "observacao": f"Medidas {dim1} x {dim2}",
                    }
                )
        return pendentes

    def marcar_baixa_realizada(self, linha: int) -> dict[str, Any]:
        col = getattr(self, "_laudo_col_letter", "AE")
        return self.update_values(f"'{TAB_MEMORIA}'!{col}{linha}", [["SIM"]])
