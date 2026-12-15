"""Gravação no Postgres: upsert de entregas, ocorrências e estado do coletor."""

import logging
import time

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger("db")


def conectar(banco, tentativas=10):
    """Conecta no Postgres; se ele ainda está subindo, espera e tenta de novo."""
    for n in range(1, tentativas + 1):
        try:
            # autocommit: cada comando vale sozinho; blocos com transaction() viram uma transação só
            return psycopg.connect(**banco, autocommit=True)
        except psycopg.OperationalError as e:
            if n == tentativas:
                raise
            log.warning("banco indisponível (%s); tentativa %d em 3 s", e.__class__.__name__, n + 1)
            time.sleep(3)


# Upsert: se o código é novo, insere; se já existe, atualiza tudo.
# Se o atualizado_em mudou, o histórico ficou velho -> historico_em volta a NULL
# (entra na fila de detalhes).
SQL_UPSERT_ENTREGA = """
INSERT INTO entregas (
    codigo_rastreio, nota_fiscal, pedido_cliente,
    destinatario_nome, destinatario_cidade, destinatario_uf,
    origem_cidade, origem_uf,
    peso_kg, volumes, valor_mercadoria, valor_frete,
    status, previsao_entrega, entregue_em, criado_em, atualizado_em,
    raw, sincronizado_em
) VALUES (
    %(codigo_rastreio)s, %(nota_fiscal)s, %(pedido_cliente)s,
    %(destinatario_nome)s, %(destinatario_cidade)s, %(destinatario_uf)s,
    %(origem_cidade)s, %(origem_uf)s,
    %(peso_kg)s, %(volumes)s, %(valor_mercadoria)s, %(valor_frete)s,
    %(status)s, %(previsao_entrega)s, %(entregue_em)s, %(criado_em)s, %(atualizado_em)s,
    %(raw)s, now()
)
ON CONFLICT (codigo_rastreio) DO UPDATE SET
    nota_fiscal         = EXCLUDED.nota_fiscal,
    pedido_cliente      = EXCLUDED.pedido_cliente,
    destinatario_nome   = EXCLUDED.destinatario_nome,
    destinatario_cidade = EXCLUDED.destinatario_cidade,
    destinatario_uf     = EXCLUDED.destinatario_uf,
    origem_cidade       = EXCLUDED.origem_cidade,
    origem_uf           = EXCLUDED.origem_uf,
    peso_kg             = EXCLUDED.peso_kg,
    volumes             = EXCLUDED.volumes,
    valor_mercadoria    = EXCLUDED.valor_mercadoria,
    valor_frete         = EXCLUDED.valor_frete,
    status              = EXCLUDED.status,
    previsao_entrega    = EXCLUDED.previsao_entrega,
    entregue_em         = EXCLUDED.entregue_em,
    criado_em           = EXCLUDED.criado_em,
    atualizado_em       = EXCLUDED.atualizado_em,
    raw                 = EXCLUDED.raw,
    sincronizado_em     = now(),
    historico_em        = CASE
        WHEN entregas.atualizado_em IS DISTINCT FROM EXCLUDED.atualizado_em THEN NULL
        ELSE entregas.historico_em
    END
RETURNING (xmax = 0) AS nova
"""

SQL_UPSERT_OCORRENCIA = """
INSERT INTO ocorrencias (codigo_rastreio, tipo, descricao, local, ocorrido_em, raw)
VALUES (%(codigo_rastreio)s, %(tipo)s, %(descricao)s, %(local)s, %(ocorrido_em)s, %(raw)s)
ON CONFLICT (codigo_rastreio, tipo, ocorrido_em) DO UPDATE SET
    descricao = EXCLUDED.descricao,
    local     = EXCLUDED.local,
    raw       = EXCLUDED.raw
"""


def _campos_entrega(item):
    """Tira do JSON do portal só os campos que viram coluna.

    .get() em tudo: campo que sumir vira NULL em vez de quebrar; campo novo
    não atrapalha e fica guardado no raw.
    """
    dest = item.get("destinatario") or {}
    orig = item.get("origem") or {}
    bruto = dict(item)
    bruto.pop("ocorrencias", None)  # o histórico vai para a tabela ocorrencias
    return {
        "codigo_rastreio": item["codigo_rastreio"],
        "nota_fiscal": item.get("nota_fiscal"),
        "pedido_cliente": item.get("pedido_cliente"),
        "destinatario_nome": dest.get("nome"),
        "destinatario_cidade": dest.get("cidade"),
        "destinatario_uf": dest.get("uf"),
        "origem_cidade": orig.get("cidade"),
        "origem_uf": orig.get("uf"),
        "peso_kg": item.get("peso_kg"),
        "volumes": item.get("volumes"),
        "valor_mercadoria": item.get("valor_mercadoria"),
        "valor_frete": item.get("valor_frete"),
        "status": item["status"],
        "previsao_entrega": item.get("previsao_entrega"),
        "entregue_em": item.get("entregue_em"),
        "criado_em": item.get("criado_em"),
        "atualizado_em": item.get("atualizado_em"),
        "raw": Jsonb(bruto),
    }


def gravar_entregas(conn, itens):
    """Upsert de uma página da lista. Devolve (novas, atualizadas)."""
    novas = 0
    with conn.transaction(), conn.cursor() as cur:
        for item in itens:
            cur.execute(SQL_UPSERT_ENTREGA, _campos_entrega(item))
            novas += cur.fetchone()[0]
    return novas, len(itens) - novas


def gravar_detalhe(conn, detalhe):
    """Grava a entrega + todo o histórico e marca o histórico como em dia."""
    codigo = detalhe["codigo_rastreio"]
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(SQL_UPSERT_ENTREGA, _campos_entrega(detalhe))
        for oc in detalhe.get("ocorrencias") or []:
            cur.execute(SQL_UPSERT_OCORRENCIA, {
                "codigo_rastreio": codigo,
                "tipo": oc.get("tipo"),
                "descricao": oc.get("descricao"),
                "local": oc.get("local"),
                "ocorrido_em": oc.get("ocorrido_em"),
                "raw": Jsonb(oc),
            })
        cur.execute("UPDATE entregas SET historico_em = now() WHERE codigo_rastreio = %s", (codigo,))
    return len(detalhe.get("ocorrencias") or [])


def marcar_sem_detalhe(conn, codigo):
    """Detalhe deu 404: marca para não ficar pedindo para sempre."""
    with conn.transaction():
        conn.execute("UPDATE entregas SET historico_em = now() WHERE codigo_rastreio = %s", (codigo,))


def pendentes_historico(conn, limite):
    """Códigos sem histórico em dia; os mais recentes primeiro."""
    rows = conn.execute(
        """SELECT codigo_rastreio FROM entregas
           WHERE historico_em IS NULL
           ORDER BY atualizado_em DESC NULLS LAST
           LIMIT %s""",
        (limite,),
    ).fetchall()
    return [r[0] for r in rows]


def contar_pendentes(conn):
    n = conn.execute("SELECT count(*) FROM entregas WHERE historico_em IS NULL").fetchone()[0]
    return n


def maior_atualizado_em(conn):
    valor = conn.execute("SELECT max(atualizado_em) FROM entregas").fetchone()[0]
    return valor


def ler_estado(conn, chave):
    row = conn.execute("SELECT valor FROM coletor_estado WHERE chave = %s", (chave,)).fetchone()
    return row[0] if row else None


def salvar_estado(conn, chave, valor):
    with conn.transaction():
        conn.execute(
            """INSERT INTO coletor_estado (chave, valor, atualizado_em) VALUES (%s, %s, now())
               ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor, atualizado_em = now()""",
            (chave, valor),
        )
