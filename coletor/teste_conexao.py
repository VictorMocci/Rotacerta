"""Teste real e leve: 1 login + 1 página com 5 entregas (2 requisições)."""

import logging

import config
from portal import Portal

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # o nosso log já mostra cada chamada
logging.getLogger("portal").setLevel(logging.DEBUG)  # mostra também as chamadas que deram certo

with Portal(config.PORTAL_URL, config.PORTAL_LOGIN, config.PORTAL_SENHA) as portal:
    dados = portal.get("/v2/entregas", params={"pagina": 1, "por_pagina": 5})

# ---------------------------------------------------------------- VOCÊ FAZ
# "dados" é um dicionário com: itens, pagina, por_pagina, total, total_paginas.
# Cada item de dados["itens"] tem "codigo_rastreio" e "status".
# Escreva aqui:
#   1) um print do total de entregas
#   2) um for que mostra o código e o status de cada item

print("Total:", dados["total"])

for item in dados["itens"]:
    print(item["codigo_rastreio"], item["status"])
