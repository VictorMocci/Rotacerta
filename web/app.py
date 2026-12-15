"""Tela do RotaSync: lista de entregas (filtro, busca, paginação) e detalhe.

A tela só lê o Postgres; quem fala com o portal é o coletor.
"""

import math
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

load_dotenv()

BANCO = {
    "host": os.environ.get("POSTGRES_HOST", "localhost"),
    "port": int(os.environ.get("POSTGRES_PORTA", "5432")),
    "dbname": os.environ.get("POSTGRES_DB", "rotasync"),
    "user": os.environ.get("POSTGRES_USER", "rotasync"),
    "password": os.environ.get("POSTGRES_PASSWORD", ""),
}
POR_PAGINA = 20
FUSO = ZoneInfo("America/Sao_Paulo")
PASTA = Path(__file__).parent

# Rótulos iguais aos do portal; status novo aparece com o próprio nome.
STATUS = {
    "aguardando_coleta": "Aguardando coleta",
    "coletada": "Coletada",
    "em_transferencia": "Em transferência",
    "em_rota_entrega": "Saiu para entrega",
    "entregue": "Entregue",
    "ocorrencia": "Com ocorrência",
    "devolvida": "Devolvida",
    "cancelada": "Cancelada",
}

app = FastAPI(title="RotaSync")
app.mount("/static", StaticFiles(directory=PASTA / "static"), name="static")
templates = Jinja2Templates(directory=PASTA / "templates")


# ---------------------------------------------------------------- formatação

def rotulo_status(s):
    return STATUS.get(s, (s or "").replace("_", " ").capitalize())


def data_hora(v):
    if isinstance(v, datetime):
        return v.astimezone(FUSO).strftime("%d/%m/%Y %H:%M")
    return "—" if v is None else str(v)


def data_curta(v):
    if isinstance(v, (date, datetime)):
        return v.strftime("%d/%m/%Y")
    return "—" if v is None else str(v)


def numero(v, casas=2):
    if v is None:
        return "—"
    texto = f"{Decimal(v):,.{casas}f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def moeda(v):
    return "—" if v is None else f"R$ {numero(v)}"


def ha_quanto(segundos):
    if segundos is None:
        return None
    s = int(segundos)
    if s < 60:
        return f"há {s} s"
    if s < 3600:
        return f"há {s // 60} min"
    return f"há {s // 3600} h"


templates.env.filters.update(
    status=rotulo_status, data_hora=data_hora, data=data_curta,
    numero=numero, moeda=moeda,
)


# ---------------------------------------------------------------- banco

def consultar(sql, params=()):
    with psycopg.connect(**BANCO, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def situacao_coletor():
    """Quando o coletor gravou pela última vez e quanto falta de histórico."""
    linha = consultar(
        """SELECT extract(epoch FROM now() - max(atualizado_em)) AS segundos,
                  (SELECT count(*) FROM entregas WHERE historico_em IS NULL) AS pendentes
           FROM coletor_estado"""
    )[0]
    return {"ultima": ha_quanto(linha["segundos"]), "pendentes": linha["pendentes"]}


# ---------------------------------------------------------------- páginas

@app.get("/", response_class=HTMLResponse)
def lista(request: Request, status: str = "", busca: str = "", pagina: int = 1):
    busca = busca.strip()
    filtros, params = [], []
    if status:
        filtros.append("status = %s")
        params.append(status)
    if busca:
        filtros.append("""(codigo_rastreio ILIKE %s OR nota_fiscal ILIKE %s
                           OR pedido_cliente ILIKE %s OR destinatario_nome ILIKE %s)""")
        params += [f"%{busca}%"] * 4
    where = ("WHERE " + " AND ".join(filtros)) if filtros else ""

    total = consultar(f"SELECT count(*) AS n FROM entregas {where}", params)[0]["n"]
    paginas = max(1, math.ceil(total / POR_PAGINA))
    pagina = min(max(1, pagina), paginas)
    entregas = consultar(
        f"""SELECT codigo_rastreio, nota_fiscal, destinatario_nome, destinatario_cidade,
                   destinatario_uf, status, previsao_entrega, atualizado_em
            FROM entregas {where}
            ORDER BY atualizado_em DESC NULLS LAST, codigo_rastreio
            LIMIT %s OFFSET %s""",
        params + [POR_PAGINA, (pagina - 1) * POR_PAGINA],
    )
    contagem = consultar("SELECT status, count(*) AS n FROM entregas GROUP BY status ORDER BY status")

    # status conhecidos na ordem do portal, depois qualquer status novo
    por_status = {c["status"]: c["n"] for c in contagem}
    ordem = [s for s in STATUS if s in por_status] + sorted(s for s in por_status if s not in STATUS)

    return templates.TemplateResponse(request, "lista.html", {
        "entregas": entregas, "total": total, "pagina": pagina, "paginas": paginas,
        "status": status, "busca": busca,
        "opcoes_status": [(s, por_status[s]) for s in ordem],
        "total_geral": sum(por_status.values()),
        "janela": janela_paginas(pagina, paginas),
        "coletor": situacao_coletor(),
    })


@app.get("/entregas/{codigo}", response_class=HTMLResponse)
def detalhe(request: Request, codigo: str):
    linhas = consultar("SELECT * FROM entregas WHERE codigo_rastreio = %s", (codigo,))
    if not linhas:
        return templates.TemplateResponse(request, "nao_encontrada.html", {
            "codigo": codigo, "coletor": situacao_coletor(),
        }, status_code=404)
    entrega = linhas[0]
    ocorrencias = consultar(
        """SELECT tipo, descricao, local, ocorrido_em FROM ocorrencias
           WHERE codigo_rastreio = %s ORDER BY ocorrido_em, id""",
        (codigo,),
    )
    return templates.TemplateResponse(request, "detalhe.html", {
        "e": entrega,
        "ocorrencias": ocorrencias,
        "ultima": (entrega["raw"] or {}).get("ultima_ocorrencia"),
        "coletor": situacao_coletor(),
    })


def janela_paginas(atual, total, lado=2):
    """Números de página para o rodapé: 1 … 4 5 [6] 7 8 … 40."""
    nums = {1, total, *range(max(1, atual - lado), min(total, atual + lado) + 1)}
    saida, anterior = [], 0
    for n in sorted(nums):
        if n - anterior > 1:
            saida.append(None)  # reticências
        saida.append(n)
        anterior = n
    return saida
