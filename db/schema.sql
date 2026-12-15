-- RotaSync: schema do banco
-- Roda automaticamente na primeira subida do Postgres (volume vazio).

-- Uma linha por entrega; chave = código de rastreio (upsert).
CREATE TABLE entregas (
    codigo_rastreio     text PRIMARY KEY,
    nota_fiscal         text,            -- texto: há notas com 5 dígitos
    pedido_cliente      text,            -- não é único (1 repetido)
    destinatario_nome   text,
    destinatario_cidade text,
    destinatario_uf     text,
    origem_cidade       text,
    origem_uf           text,
    peso_kg             numeric(10,2),
    volumes             integer,
    valor_mercadoria    numeric(12,2),
    valor_frete         numeric(12,2),
    status              text NOT NULL,   -- texto livre: o portal pode criar status novos
    previsao_entrega    date,
    entregue_em         timestamptz,
    criado_em           timestamptz,
    atualizado_em       timestamptz,     -- base do incremental
    historico_em        timestamptz,     -- quando buscamos o detalhe; NULL = histórico pendente
    raw                 jsonb NOT NULL,  -- JSON bruto do portal (campos novos não se perdem)
    sincronizado_em     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX entregas_status_idx        ON entregas (status);
CREATE INDEX entregas_atualizado_em_idx ON entregas (atualizado_em);

-- ============================================================
-- VOCÊ FAZ: tabela ocorrencias
--   - ligada a entregas por codigo_rastreio (FOREIGN KEY)
--   - tipo (texto livre), descricao, local, ocorrido_em (timestamptz)
--   - raw jsonb
--   - UNIQUE (codigo_rastreio, tipo, ocorrido_em)
--   - um índice que ajude a listar o histórico de uma entrega em ordem
-- ============================================================
CREATE TABLE ocorrencias (
    id  bigserial PRIMARY KEY,
    codigo_rastreio text NOT NULL REFERENCES entregas (codigo_rastreio),
    tipo    text NOT NULL,
    descricao text,
    local text,
    ocorrido_em timestamptz NOT NULL,
    raw jsonb NOT NULL,
    UNIQUE (codigo_rastreio, tipo, ocorrido_em)
);

-- procura pelo código, já em ordem de data (tela de detalhe)
CREATE INDEX ocorrencias_entrega_idx ON ocorrencias (codigo_rastreio, ocorrido_em);

-- Estado do coletor (ponto de corte do incremental etc.), chave/valor.
CREATE TABLE coletor_estado (
    chave         text PRIMARY KEY,
    valor         text,
    atualizado_em timestamptz NOT NULL DEFAULT now()
);
