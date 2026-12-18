# RotaSync

Coletor e painel de entregas do portal RotaCerta (desafio técnico).

O RotaSync mantém uma cópia local de todas as entregas da empresa no portal, com o histórico completo de ocorrências, e se atualiza sozinho em quase tempo real. Ele tem três partes:

- **Coletor** (Python + httpx): entra no portal, faz a carga inicial e depois busca só o que mudou.
- **Base** (PostgreSQL): uma linha por entrega e uma por ocorrência, sem duplicar.
- **Tela** (FastAPI + Jinja2): lista com filtro por status, busca e paginação, e detalhe com o histórico.

## Como subir do zero

Precisa de Docker com Compose.

1. Copie o arquivo de exemplo e preencha o login, a senha do portal e uma senha para o banco:
   ```powershell
   copy .env.example .env
   notepad .env
   ```
2. Suba tudo:
   ```powershell
   docker compose up -d --build
   ```
3. Abra http://localhost:8000.

A lista aparece em cerca de 1 minuto (carga de todas as páginas). O histórico completo de cada entrega vai chegando em segundo plano: é uma chamada de detalhe por entrega (eram cerca de 4.000 em 17/12, e o portal cria entregas o tempo todo), o que leva mais de uma hora no ritmo de uma requisição por segundo. O topo da tela mostra quando foi a última sincronização e quantos históricos ainda faltam.

Comandos úteis:

| Para | Comando |
|---|---|
| ver o coletor trabalhando | `docker compose logs -f coletor` |
| parar tudo (os dados ficam) | `docker compose stop` |
| começar com o banco vazio | `docker compose down -v` e depois `docker compose up -d --build` |

Variáveis do `.env` (ver `.env.example`):

| Variável | Para que serve |
|---|---|
| `PORTAL_URL`, `PORTAL_LOGIN`, `PORTAL_SENHA` | acesso ao portal; ficam só no `.env`, que não vai para o git |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | banco local |
| `POSTGRES_PORTA` | porta do banco no computador (padrão 5432) |
| `INTERVALO_CICLO` | segundos entre um ciclo incremental e outro (padrão 30) |
| `WEB_PORTA` | porta da tela (padrão 8000) |

## Arquitetura

```
             1 req/s, com login, renovação e retry
  Portal  <───────────────────────────────────────  Coletor
 RotaCerta                                           │  upsert
                                                     ▼
                         Tela  ── só leitura ──>  PostgreSQL
                    (localhost:8000)
```

A tela nunca fala com o portal: ela só lê o banco. Se o portal cair, a tela continua mostrando os últimos dados.

| Pasta | Conteúdo |
|---|---|
| `coletor/portal.py` | cliente HTTP: sessão, ritmo, limite, retry, checagem do `content-type` |
| `coletor/coletor.py` | carga completa, ciclo incremental e fila de históricos |
| `coletor/db.py` | upsert de entregas e ocorrências |
| `coletor/teste_conexao.py` | teste leve: 1 login e 1 página |
| `web/` | tela (FastAPI, templates Jinja2, CSS) |
| `db/schema.sql` | tabelas, criadas na primeira subida do Postgres |

### Banco

- `entregas`: chave `codigo_rastreio`. Colunas para cada campo pedido, mais `raw` (o JSON bruto do portal) e `historico_em` (quando o histórico foi buscado; `NULL` = pendente).
- `ocorrencias`: uma linha por evento do histórico, com chave única `codigo_rastreio + tipo + ocorrido_em`.
- `coletor_estado`: chave/valor com o progresso do coletor (página da carga, último ciclo).

`nota_fiscal` é texto, porque há notas com 5 dígitos e o zero à esquerda não pode se perder. `status` e `tipo` são texto livre, sem lista fechada: durante o mapeamento apareceram tipos de ocorrência novos (`avaria`, `nova_tentativa`, `endereco_nao_localizado`), e a tela mostra qualquer status novo com o próprio nome.

## Como o portal foi descoberto

O portal não tem documentação de API. O caminho foi:

1. **Navegar pela tela com as ferramentas do navegador abertas (aba Rede)** e anotar cada chamada que a página faz: endereço, cabeçalhos, parâmetros e o formato da resposta. A API fica em `/api/_`, e as entregas em `GET /v2/entregas` (lista) e `GET /v2/entregas/{codigo}` (detalhe).
2. **Ler o código JavaScript da página** para achar o que a tela não mostra: o login (`POST /auth/sessao`), a renovação (`POST /auth/renovar`), o cabeçalho obrigatório `X-RC-Client`, o tratamento de `token_expirado` e de 429, e a página HTML de manutenção (503).
3. **Testar parâmetros um a um, com poucas chamadas**: `por_pagina` máximo de 50, as ordenações aceitas, o filtro `atualizado_desde` (inclusivo, aceita fuso) e os erros de parâmetro.

O que não foi testado de propósito: provocar 429 ou derrubar a sessão. O manual avisa que o comportamento no portal é observado, então essas partes seguem o que o código do próprio portal faz e o que os cabeçalhos dizem.

Achados que mudaram o desenho:

- A lista não traz o histórico, só a última ocorrência. O histórico exige uma chamada de detalhe por entrega.
- Com a ordem padrão (mais novas primeiro), entregas criadas durante a paginação empurram as outras para a página seguinte, e itens se repetem ou somem entre páginas.
- O portal devolve 500 e 503 aleatórios (cerca de 6 em 170 chamadas), que somem ao repetir.
- `x-ratelimit-limit: 60` vem em toda resposta: são 60 requisições por minuto.

## Decisões

### Sessão

O token de acesso vale 10 minutos. O coletor guarda o token e o cookie de renovação só na memória, nunca em disco nem no banco.

- 401 com `token_expirado` → renova uma vez (`/auth/renovar`) e repete a chamada.
- A renovação falhou, ou veio outro 401 → **um** login novo e repete.
- Ainda 401 → desiste dessa rodada com erro no log. Nunca há login em laço.
- O login recusado (`credenciais_invalidas`, `acesso_expirado`, `conta_nao_ativada`) para o coletor com uma mensagem clara. O Docker usa `restart: on-failure` e o coletor sai com código 0 de propósito, para não ser reiniciado em laço.
- Login com `limite_excedido` → espera 5 minutos antes de tentar de novo.

### Limite de requisições

- Uma requisição por vez, com no mínimo 1,1 s entre elas (cerca de 54 por minuto, abaixo das 60).
- Se `x-ratelimit-remaining` chega a 2, o coletor espera o `x-ratelimit-reset` antes da próxima.
- Em 429, espera o `Retry-After`; se ele não vier, usa o `x-ratelimit-reset`. Depois de 5 seguidos, desiste da rodada e espera o próximo ciclo.

### Falhas

- 500, 502, 503, 504 e timeout: até 5 novas tentativas, esperando 2, 4, 8, 16 e 30 s.
- 503 em HTML é o modo manutenção: a espera é de 60 s.
- O `content-type` é conferido antes de ler JSON; uma página HTML nunca é lida como dado.
- Se as tentativas acabam, o ciclo é abortado e recomeça em 30 s. O que já foi gravado fica gravado.
- Se a carga inicial cair no meio, ela continua da última página concluída.
- Se o banco cair, o coletor reconecta.

### Duplicidade

- Entregas: upsert por `codigo_rastreio` (`INSERT ... ON CONFLICT DO UPDATE`). A mesma entrega lida duas vezes vira uma linha só, sempre no estado mais recente.
- Ocorrências: chave única `codigo_rastreio + tipo + ocorrido_em`. Buscar o histórico de novo não duplica nada.
- A carga inicial pagina com `ordenar=criado_em` (mais antigas primeiro): entregas novas entram no fim e nada se desloca.

### Atualização

- A cada 30 s, o coletor pede `atualizado_desde=<maior atualizado_em gravado>` com `ordenar=-atualizado_em`. Se algo muda durante a paginação, sobe para a página 1, já lida: as outras podem se repetir, mas nunca são puladas. O que subiu entra no ciclo seguinte. O filtro é inclusivo, então a última entrega gravada sempre volta, e o upsert absorve.
- Quando o `atualizado_em` de uma entrega muda, o upsert zera o `historico_em` e ela entra na fila de históricos.
- O tempo que sobra em cada ciclo é usado para buscar históricos da fila, dos mais recentes para os mais antigos. Assim a lista fica em dia desde o começo e o histórico completa em segundo plano.
- A tela se recarrega sozinha a cada 30 s (menos enquanto alguém digita na busca). No detalhe de uma entrega cujo histórico ainda não chegou, aparece um aviso com a última ocorrência.

### Campos novos

O JSON bruto de cada entrega e de cada ocorrência fica na coluna `raw`. O mapeamento para colunas usa `.get()` em tudo: um campo novo não quebra nada e não se perde, e um campo que sumir vira `NULL`.

### Tela

A tela é HTML gerado no servidor (Jinja2), sem React: o pedido era uma interface mínima, e assim o projeto fica com uma linguagem só e sem etapa de build. A busca por código, nota fiscal, pedido ou destinatário (bônus) é feita no banco.

## O que ficou de fora

- **Testes automatizados.** O cliente HTTP foi testado contra um portal falso (401, renovação, 429, 500/503, manutenção, timeout, resposta que não é JSON), mas esse roteiro não está no repositório como suíte de testes.
- **Detalhes em paralelo.** Seria mais rápido, mas o limite é de 60 por minuto e o portal observa o comportamento; uma por vez é o seguro.
- **Renovação antes de vencer.** O token é renovado quando o portal responde `token_expirado`, não antes. Custa uma chamada a mais a cada 10 minutos.
- **Entregas removidas do portal.** Se o detalhe responde 404, a entrega é marcada e não é mais pedida, mas continua no banco.
- **Busca sem acento.** A busca diferencia acentos, como a do portal.
- **Indicadores do painel.** O manual diz que não precisam ser guardados.

## Uso de IA

O projeto foi feito com o Claude Code como par de programação: mapeamento do portal, plano de cada etapa antes do código, revisão das regras de sessão e limite, e testes. As decisões e o entendimento de cada parte foram conferidos etapa por etapa.
