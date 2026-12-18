"""Coletor RotaSync: carga inicial, histórico e atualização contínua.

Fluxo:
  1. Carga completa da lista (se ainda não foi feita): todas as páginas,
     ordenadas por criado_em (mais antigas primeiro, nada se desloca).
  2. Laço sem fim, a cada INTERVALO_CICLO segundos:
       a. incremental: o que mudou desde o maior atualizado_em gravado;
       b. no tempo que sobra até o próximo ciclo: detalhes da fila de
          histórico (entregas com historico_em NULL).
"""

import argparse
import logging
import sys
import time

import config
import db
from portal import Portal, PortalErro

log = logging.getLogger("coletor")

POR_PAGINA = 50
# Erros de login que não se resolvem esperando: parar com mensagem clara.
ERROS_FATAIS = {"credenciais_invalidas", "acesso_expirado", "conta_nao_ativada"}
ESPERA_APOS_ERRO = 30       # portal fora do ar mesmo depois dos retries
ESPERA_LIMITE_LOGIN = 300   # login com limite_excedido: o portal pede minutos


def paginar(portal, params, pagina=1):
    """Percorre as páginas da lista a partir de 'pagina'; entrega (página, dados) uma a uma."""
    while True:
        dados = portal.get("/v2/entregas", params={**params, "pagina": pagina, "por_pagina": POR_PAGINA})
        yield pagina, dados
        if not dados.get("itens") or pagina >= dados.get("total_paginas", 1):
            return
        pagina += 1


def carga_completa(portal, conn):
    """Carga de todas as páginas, mais antigas primeiro.

    Grava a última página concluída: se o portal cair no meio, a próxima
    tentativa continua dali (com ordenar=criado_em as páginas não se deslocam).
    """
    inicio = int(db.ler_estado(conn, "carga_pagina") or 0) + 1
    log.info("carga completa: %s", "início" if inicio == 1 else f"retomando da página {inicio}")
    total_novas = total_atual = 0
    for pagina, dados in paginar(portal, {"ordenar": "criado_em"}, inicio):
        novas, atual = db.gravar_entregas(conn, dados["itens"])
        db.salvar_estado(conn, "carga_pagina", str(pagina))
        total_novas += novas
        total_atual += atual
        log.info("carga completa: página %d/%d, %d itens (%d novas)",
                 pagina, dados.get("total_paginas", 1), len(dados["itens"]), novas)
    db.salvar_estado(conn, "carga_completa_em", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    log.info("carga completa: fim (%d novas, %d já existiam)", total_novas, total_atual)


def incremental(portal, conn):
    """Busca o que mudou desde o maior atualizado_em gravado.

    Ordem -atualizado_em (mais recentes primeiro): se algo mudar enquanto
    paginamos, ele pula para a página 1 (já lida) e as demais só se repetem,
    nunca são puladas. O que pulou para o início entra no próximo ciclo.
    O limite é inclusivo (>=), então a última entrega gravada volta de novo:
    o upsert absorve.
    """
    desde = db.maior_atualizado_em(conn)
    if desde is None:
        return carga_completa(portal, conn)
    novas = mudaram = 0
    for _, dados in paginar(portal, {"ordenar": "-atualizado_em", "atualizado_desde": desde.isoformat()}):
        n, a = db.gravar_entregas(conn, dados["itens"])
        novas += n
        mudaram += a
    db.salvar_estado(conn, "ultimo_ciclo_em", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    log.info("incremental desde %s: %d novas, %d revistas; fila de histórico: %d",
             desde.isoformat(timespec="seconds"), novas, mudaram, db.contar_pendentes(conn))


def historico(portal, conn, ate):
    """Busca detalhes da fila até o horário 'ate' (monotônico)."""
    feitos = 0
    while time.monotonic() < ate:
        codigos = db.pendentes_historico(conn, 10)
        if not codigos:
            break
        for codigo in codigos:
            if time.monotonic() >= ate:
                break
            try:
                detalhe = portal.get(f"/v2/entregas/{codigo}")
            except PortalErro as e:
                if e.status == 404:
                    log.warning("detalhe %s: 404, entrega sumiu do portal", codigo)
                    db.marcar_sem_detalhe(conn, codigo)
                    continue
                raise
            n = db.gravar_detalhe(conn, detalhe)
            feitos += 1
            log.debug("histórico %s: %d ocorrências", codigo, n)
    if feitos:
        log.info("histórico: %d entregas nesta rodada; faltam %d", feitos, db.contar_pendentes(conn))


def rodar(uma_vez=False, max_historico=None):
    conn = db.conectar(config.BANCO)
    with Portal(config.PORTAL_URL, config.PORTAL_LOGIN, config.PORTAL_SENHA) as portal:
        while True:
            inicio = time.monotonic()
            try:
                if db.ler_estado(conn, "carga_completa_em") is None:
                    carga_completa(portal, conn)
                else:
                    incremental(portal, conn)
                prazo = inicio + config.INTERVALO_CICLO
                if max_historico is not None:  # modo teste: limita quantos detalhes
                    prazo = time.monotonic() + max_historico * 1.2
                historico(portal, conn, prazo)
            except PortalErro as e:
                if e.erro in ERROS_FATAIS:
                    log.error("portal recusou o acesso (%s: %s); parando", e.erro, e.mensagem)
                    # código 0 de propósito: com restart on-failure o Docker NÃO
                    # reinicia, senão viraria login em laço
                    sys.exit(0)
                espera = ESPERA_LIMITE_LOGIN if e.erro == "limite_excedido" else ESPERA_APOS_ERRO
                log.error("falha no portal (%s); nova tentativa em %d s", e, espera)
                time.sleep(espera)
                continue
            except db.psycopg.OperationalError as e:
                log.error("conexão com o banco caiu (%s); reconectando", e.__class__.__name__)
                conn = db.conectar(config.BANCO)
                continue
            if uma_vez:
                return
            sobra = inicio + config.INTERVALO_CICLO - time.monotonic()
            if sobra > 0:
                time.sleep(sobra)


def main():
    parser = argparse.ArgumentParser(description="Coletor RotaSync")
    parser.add_argument("--uma-vez", action="store_true", help="roda um ciclo só e sai")
    parser.add_argument("--max-historico", type=int, help="limita os detalhes do ciclo (teste)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        rodar(uma_vez=args.uma_vez, max_historico=args.max_historico)
    except KeyboardInterrupt:
        log.info("parado pelo usuário")


if __name__ == "__main__":
    main()
