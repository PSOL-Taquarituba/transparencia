"""Banco público: tabelas limpas e ligadas, conciliações e alertas, num SQLite à parte.

    python3 -m acervo.publico            # gera dados/publico/acervo-publico.sqlite (+ .gz)

Camada 1 é o próprio acervo (versões seladas e arquivos brutos). Este módulo monta a camada 2
(tabelas por assunto: despesa_evento, empenho, fornecedor, licitacao, contrato, ata, aditivo, item,
documento, receita, dca, repasse, ligacao) e a camada 3 (conciliacao e alerta), a partir do estado
atual do acervo, já com CPF mascarado. É regerado depois das coletas; nada aqui é selado: o selo da
última execução usada fica na tabela meta, e cada linha aponta para o registro de origem (id_registro,
que abre em /registro/<id>).

O arquivo é escrito ao lado e trocado de uma vez: quem está consultando nunca vê um banco pela metade.
O site serve este banco para /api/gastos, /api/sql (somente leitura) e para download.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

from . import banco, resumos
from .privacidade import mascarar_obj
from .tce_detalhe import normalizar_nome

VERSAO_ESQUEMA = 2
NOME_ARQUIVO = "acervo-publico.sqlite"
FONTE_PNCP = "https://pncp.gov.br/app/editais/46634218000107/{ano}/{seq}"
TOLERANCIA_CONCILIACAO = 0.01        # até 1% de diferença conta como "bate" (arredondamentos e estornos)
DIAS_SEM_RESULTADO = 90
ANOS_LICITACAO_ANTIGA = 4


def pasta():
    return banco.PASTA_DADOS / "publico"


def arquivo():
    return pasta() / NOME_ARQUIVO


# ---------------------------------------------------------------- dicionário de dados

TABELAS = {
    **resumos.TABELAS,
    "meta": ("Quando e de qual coleta o banco foi gerado.", {
        "chave": "nome do dado", "valor": "valor"}),
    "despesa_evento": ("Uma linha por evento de despesa do TCE-SP (arquivo anual com classificação completa). "
                       "Empenhado, Reforço, Anulação, Valor Liquidado e Valor Pago são etapas do mesmo gasto: "
                       "nunca some eventos diferentes. Para o desembolso use evento = 'Valor Pago'.", {
        "id_registro": "id no acervo (/registro/<id>)", "id_tce": "id_despesa_detalhe do TCE-SP",
        "ano": "exercício", "mes": "mês de referência", "data": "data do evento (AAAA-MM-DD)",
        "orgao": "órgão (Prefeitura, Câmara, Caixa de Aposentadoria)",
        "evento": "Empenhado, Reforço, Anulação, Valor Liquidado ou Valor Pago", "empenho": "número do empenho",
        "fornecedor": "nome do credor", "fornecedor_documento": "CNPJ formatado ou CPF mascarado",
        "fornecedor_tipo": "PJ ou PF", "funcao_codigo": "função de governo (2 dígitos)", "funcao": "nome da função",
        "subfuncao_codigo": "função.subfunção, ex.: 12.306", "subfuncao": "nome da subfunção",
        "programa_codigo": "código do programa", "programa": "nome do programa", "acao_codigo": "código da ação",
        "acao": "nome da ação", "fonte_recurso": "fonte de recurso (TESOURO, transferências federais...)",
        "codigo_aplicacao": "código de aplicação", "aplicacao": "descrição do código de aplicação",
        "modalidade_licitacao": "modalidade informada ao TCE", "elemento_codigo": "natureza da despesa (8 dígitos)",
        "elemento": "descrição do elemento", "historico": "histórico do empenho", "valor": "valor em reais",
        "licitacao_id": "licitação citada no histórico (tabela licitacao), quando houver"}),
    "empenho": ("Uma linha por empenho (ano, órgão, número), com os totais de cada etapa e a classificação.", {
        "ano": "exercício", "orgao": "órgão", "empenho": "número", "fornecedor": "credor",
        "fornecedor_documento": "CNPJ ou CPF mascarado", "funcao_codigo": "função", "subfuncao_codigo": "função.subfunção",
        "subfuncao": "nome da subfunção", "programa": "programa", "acao": "ação", "elemento_codigo": "natureza",
        "elemento": "descrição", "fonte_recurso": "fonte de recurso", "modalidade_licitacao": "modalidade (TCE)",
        "historico": "histórico do empenho", "empenhado": "soma de Empenhado", "reforco": "soma de Reforço",
        "anulado": "soma de Anulação", "liquidado": "soma de Valor Liquidado", "pago": "soma de Valor Pago",
        "primeira_data": "data do primeiro evento", "ultima_data": "data do último evento",
        "licitacao_id": "licitação citada no histórico, quando houver"}),
    "fornecedor": ("Credores e contratados, pelo documento (CNPJ ou CPF mascarado) ou, sem documento, pelo nome.", {
        "fornecedor_id": "documento ou 'nome:<NOME>'", "documento": "CNPJ formatado ou CPF mascarado",
        "tipo": "PJ ou PF", "nome": "nome mais usado", "variacoes_nome": "outras grafias, separadas por ' | '",
        "pago_total": "soma de Valor Pago em todos os anos (TCE)", "anos_com_pagamento": "anos, separados por vírgula",
        "contratos_pncp": "contratos no PNCP com esse documento"}),
    "licitacao": ("Licitações e compras diretas: as do PNCP e as citadas no histórico dos empenhos que não estão "
                  "no PNCP. chave = ano|modalidade|número.", {
        "licitacao_id": "id interno (controle PNCP ou 'tce:<chave>')", "origem": "pncp ou historico_tce",
        "chave": "ano|família da modalidade|número", "ano": "ano da modalidade", "modalidade": "família (PREGAO, DISPENSA...)",
        "modalidade_nome": "nome completo", "numero": "número da modalidade", "processo": "processo administrativo",
        "processo_ano": "ano do processo", "objeto": "objeto", "situacao": "situação no PNCP",
        "valor_estimado": "estimado", "valor_homologado": "homologado (vazio se ainda sem resultado)",
        "registro_de_precos": "1 se é registro de preços", "abertura_propostas": "data e hora",
        "encerramento_propostas": "data e hora", "itens": "itens no PNCP", "itens_em_andamento": "itens Em andamento",
        "itens_com_resultado": "itens com resultado", "empenhado": "empenhado ligado (TCE)", "pago": "pago ligado (TCE)",
        "id_registro": "id no acervo", "link": "página de origem"}),
    "contrato": ("Contratos do PNCP.", {
        "controle_pncp": "id PNCP", "licitacao_id": "compra de origem", "numero": "número", "processo": "processo",
        "fornecedor": "contratado", "fornecedor_documento": "CNPJ ou CPF mascarado", "objeto": "objeto",
        "valor_global": "valor global", "valor_inicial": "valor inicial", "data_assinatura": "assinatura",
        "vigencia_inicio": "início", "vigencia_fim": "fim", "id_registro": "id no acervo", "link": "origem"}),
    "ata": ("Atas de registro de preços do PNCP. Os vencedores vêm dos itens da compra (o PNCP não os põe na ata).", {
        "controle_pncp": "id PNCP", "licitacao_id": "compra de origem", "numero": "número", "ano": "ano",
        "objeto": "objeto", "vigencia_inicio": "início", "vigencia_fim": "fim", "cancelada": "1 se cancelada",
        "fornecedores_itens": "vencedores nos itens da compra (derivado)",
        "valor_homologado_itens": "soma homologada dos itens da compra (derivado)", "id_registro": "id no acervo",
        "link": "origem"}),
    "aditivo": ("Termos aditivos do PNCP.", {
        "controle_contrato": "contrato", "numero_termo": "termo", "tipo": "tipo", "data": "assinatura",
        "valor_acrescido": "acréscimo", "prazo_aditado_dias": "dias", "vigencia_fim": "novo fim",
        "fornecedor": "contratado", "objeto": "objeto", "id_registro": "id no acervo", "link": "origem"}),
    "item": ("Itens das compras do PNCP, com situação e vencedores.", {
        "licitacao_id": "compra", "numero_item": "item", "descricao": "descrição", "quantidade": "quantidade",
        "unidade": "unidade", "valor_estimado": "total estimado", "valor_homologado": "total homologado",
        "situacao": "Em andamento, Homologado, Deserto...", "fornecedores": "vencedores", "id_registro": "id no acervo"}),
    "documento": ("Matérias do Diário Oficial (resumo publicado pela Prefeitura, não o PDF inteiro), com números "
                  "normalizados: 083/2021 e 83/21 viram 83/2021.", {
        "id_registro": "id no acervo", "data": "data", "edicao": "edição", "categoria": "categoria",
        "subcategoria": "subcategoria", "texto": "texto da matéria", "numeros": "números N/AAAA, separados por espaço",
        "processo_ref": "processo citado", "modalidade_ref": "modalidade citada", "contrato_ref": "contrato citado",
        "link": "PDF"}),
    "receita": ("Receitas arrecadadas (TCE-SP), por mês, órgão e fonte de recurso.", {
        "id_registro": "id no acervo", "ano": "ano", "mes": "mês", "orgao": "órgão", "fonte_recurso": "fonte",
        "codigo_aplicacao": "aplicação", "alinea": "alínea", "subalinea": "subalínea", "valor": "valor"}),
    "dca": ("Contas anuais (Siconfi/DCA). Totais e subtotais se sobrepõem: não some linhas.", {
        "id_registro": "id no acervo", "ano": "exercício", "indicador": "nome interno", "anexo": "anexo",
        "coluna": "coluna", "conta": "conta como publicada", "funcao_codigo": "função, quando a linha é do anexo I-E",
        "subfuncao_codigo": "função.subfunção, quando a linha é de uma subfunção", "valor": "valor"}),
    "repasse": ("Repasses federais do FNDE por ano (PNAE: merenda; PNATE: transporte escolar).", {
        "id_registro": "id no acervo", "ano": "ano", "programa": "PNAE ou PNATE", "valor": "total repassado",
        "ordens": "ordens bancárias"}),
    "ligacao": ("Ligações entre tabelas, com o método usado e o grau de certeza (alta, media, baixa).", {
        "origem_tipo": "tabela de origem", "origem_id": "id na origem", "destino_tipo": "tabela de destino",
        "destino_id": "id no destino", "metodo": "como a ligação foi feita", "certeza": "alta, media ou baixa"}),
    "conciliacao": ("Conferências automáticas entre fontes, com status bate, nao_bate, sem_dado ou informativo.", {
        "tipo": "qual conferência", "ano": "ano", "chave": "função, subfunção ou programa", "descricao": "o que se compara",
        "fonte_a": "primeira fonte", "valor_a": "valor", "fonte_b": "segunda fonte", "valor_b": "valor",
        "diferenca": "valor_a - valor_b", "status": "bate, nao_bate, sem_dado ou informativo", "metodo": "regra"}),
    "alerta": ("Situações que merecem olhar, cada uma com a regra e o que ela prova e não prova. Alerta não é acusação.", {
        "tipo": "regra", "ano": "ano", "referencia_tipo": "tabela", "referencia_id": "id", "titulo": "resumo",
        "valor": "valor envolvido", "regra": "como foi detectado", "prova": "o que o alerta mostra",
        "nao_prova": "o que o alerta não mostra", "link": "onde conferir"}),
}

INDICES = [
    "CREATE UNIQUE INDEX ix_ficha ON ficha(licitacao_id)",
    "CREATE INDEX ix_pagamento ON pagamento_mensal(mes, orgao)",
    "CREATE INDEX ix_cobertura ON cobertura(ibge, fonte)",
    "CREATE INDEX ix_desp_ano_evento ON despesa_evento(ano, evento)",
    "CREATE INDEX ix_desp_subfuncao ON despesa_evento(subfuncao_codigo, ano)",
    "CREATE INDEX ix_desp_funcao ON despesa_evento(funcao_codigo, ano)",
    "CREATE INDEX ix_desp_empenho ON despesa_evento(ano, orgao, empenho)",
    "CREATE INDEX ix_desp_fornecedor ON despesa_evento(fornecedor_documento)",
    "CREATE INDEX ix_desp_licitacao ON despesa_evento(licitacao_id)",
    "CREATE INDEX ix_emp_subfuncao ON empenho(subfuncao_codigo, ano)",
    "CREATE INDEX ix_emp_licitacao ON empenho(licitacao_id)",
    "CREATE INDEX ix_lic_chave ON licitacao(chave)",
    "CREATE INDEX ix_item_lic ON item(licitacao_id)",
    "CREATE INDEX ix_contrato_forn ON contrato(fornecedor_documento)",
    "CREATE INDEX ix_lig_origem ON ligacao(origem_tipo, origem_id)",
    "CREATE INDEX ix_lig_destino ON ligacao(destino_tipo, destino_id)",
    "CREATE INDEX ix_doc_registro ON documento(id_registro)",
    "CREATE INDEX ix_doc_data ON documento(data)",
    "CREATE INDEX ix_conc ON conciliacao(tipo, ano)",
    "CREATE INDEX ix_alerta ON alerta(tipo, ano)",
]


# ---------------------------------------------------------------- utilidades

def familia_modalidade(nome):
    """Família comparável entre PNCP, TCE e o histórico: PREGAO, DISPENSA, INEXIGIBILIDADE..."""
    m = normalizar_nome(nome)
    for k in ("PREGAO", "DISPENSA", "INEXIGIBILIDADE", "CONCORRENCIA", "TOMADA", "CONVITE", "CREDENCIAMENTO",
              "LEILAO", "CONCURSO", "DIALOGO"):
        if k in m:
            return k
    if "CHAMADA" in m or "CHAMAMENTO" in m:
        return "CHAMADA"
    return m or None


def numero_e_ano(s):
    """'000146/26' -> (146, 2026); '181/2025' -> (181, 2025); outra coisa -> None."""
    m = re.fullmatch(r"0*(\d{1,8})\s*/\s*(\d{4}|\d{2})", (s or "").strip())
    if not m:
        return None
    a = int(m[2])
    return int(m[1]), (a + 2000 if a < 100 else a)


def _ler(con, fonte):
    for rid, dados in con.execute(
            "SELECT r.id, v.dados FROM registros r JOIN versoes v ON v.hash = r.hash "
            "WHERE r.fonte = ? AND r.removido = 0 ORDER BY r.id", (fonte,)):
        yield rid, mascarar_obj(json.loads(dados))


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _criar(dst):
    for nome, (_, colunas) in TABELAS.items():
        dst.execute(f"CREATE TABLE {nome} ({', '.join(colunas)})")


def _inserir(dst, tabela, linhas):
    colunas = list(TABELAS[tabela][1])
    dst.executemany(f"INSERT INTO {tabela} ({', '.join(colunas)}) VALUES ({', '.join('?' * len(colunas))})",
                    ([l.get(c) for c in colunas] for l in linhas))


# ---------------------------------------------------------------- camada 2

def despesas(src):
    linhas = []
    for rid, d in _ler(src, "tce_despesas_detalhe"):
        lic = d.get("licitacao") or {}
        linhas.append({
            "id_registro": rid, "id_tce": d.get("id_tce"), "ano": d.get("ano"), "mes": d.get("mes"),
            "data": d.get("data"), "orgao": d.get("orgao"), "evento": d.get("evento"), "empenho": d.get("empenho"),
            "fornecedor": d.get("pessoa"), "fornecedor_documento": d.get("fornecedor_documento"),
            "fornecedor_tipo": d.get("fornecedor_tipo"),
            **{k: d.get(k) for k in ("funcao_codigo", "funcao", "subfuncao_codigo", "subfuncao", "programa_codigo",
                                     "programa", "acao_codigo", "acao", "fonte_recurso", "codigo_aplicacao",
                                     "aplicacao", "modalidade_licitacao", "elemento_codigo", "elemento", "historico")},
            "valor": d.get("valor"), "_lic": lic,
        })
    return linhas


def empenhos(desp):
    grupos = defaultdict(list)
    for e in desp:
        grupos[(e["ano"], e["orgao"], e["empenho"])].append(e)
    saida = []
    for (ano, orgao, num), evs in grupos.items():
        base = next((e for e in evs if e["evento"] == "Empenhado"), evs[0])
        soma = Counter()
        for e in evs:
            if e["valor"] is not None:
                soma[e["evento"]] += e["valor"]
        datas = sorted(e["data"] for e in evs if e["data"])
        saida.append({
            "ano": ano, "orgao": orgao, "empenho": num, "fornecedor": base["fornecedor"],
            "fornecedor_documento": base["fornecedor_documento"],
            **{k: base[k] for k in ("funcao_codigo", "subfuncao_codigo", "subfuncao", "programa", "acao",
                                    "elemento_codigo", "elemento", "fonte_recurso", "modalidade_licitacao", "historico")},
            "empenhado": round(soma["Empenhado"], 2), "reforco": round(soma["Reforço"], 2),
            "anulado": round(soma["Anulação"], 2), "liquidado": round(soma["Valor Liquidado"], 2),
            "pago": round(soma["Valor Pago"], 2),
            "primeira_data": datas[0] if datas else None, "ultima_data": datas[-1] if datas else None,
            "licitacao_id": base.get("licitacao_id"),
        })
    return saida


def licitacoes_pncp(src):
    lics = {}
    for rid, d in _ler(src, "pncp_licitacoes"):
        ctrl = d.get("controle_pncp")
        if not ctrl:
            continue
        ano, num = _int(d.get("ano")), _int(d.get("numero"))
        fam = familia_modalidade(d.get("modalidade"))
        proc = numero_e_ano(d.get("processo"))
        lics[ctrl] = {
            "licitacao_id": ctrl, "origem": "pncp", "chave": f"{ano}|{fam}|{num}" if ano and num is not None else None,
            "ano": ano, "modalidade": fam, "modalidade_nome": d.get("modalidade"), "numero": num,
            "processo": proc[0] if proc else None, "processo_ano": proc[1] if proc else None,
            "objeto": d.get("objeto"), "situacao": d.get("situacao"), "valor_estimado": d.get("valor_estimado"),
            "valor_homologado": d.get("valor_homologado"),
            "registro_de_precos": 1 if d.get("srp_registro_de_precos") else 0,
            "abertura_propostas": d.get("abertura_propostas"), "encerramento_propostas": d.get("encerramento_propostas"),
            "itens": 0, "itens_em_andamento": 0, "itens_com_resultado": 0, "id_registro": rid, "link": d.get("link"),
        }
    return lics


def ligar_despesas(desp, lics):
    """Liga cada evento à licitação citada no histórico. Certeza alta quando modalidade+número e processo apontam
    a mesma compra do PNCP; média quando só um deles bate (e é único); sem PNCP, a licitação vira linha
    'historico_tce'. Devolve as ligações e as licitações novas."""
    por_chave, por_proc = defaultdict(list), defaultdict(list)
    for l in lics.values():
        if l["chave"]:
            por_chave[l["chave"]].append(l["licitacao_id"])
        if l["processo"] is not None:
            por_proc[(l["processo"], l["processo_ano"])].append(l["licitacao_id"])
    ligacoes, novas, vistos = [], {}, set()
    for e in desp:
        lic = e.pop("_lic", None) or {}
        e["licitacao_id"] = None
        if not lic:
            continue
        chave = (f"{lic['ano']}|{familia_modalidade(lic['modalidade'])}|{lic['numero']}"
                 if lic.get("ano") and lic.get("numero") is not None else None)
        por_c = por_chave.get(chave, []) if chave else []
        por_p = por_proc.get((lic["processo"], lic["ano_processo"]), [])
        comum = set(por_c) & set(por_p)
        if len(comum) == 1:
            destino, certeza, metodo = comum.pop(), "alta", "histórico: modalidade, número e processo batem com o PNCP"
        elif len(por_c) == 1:
            destino, certeza, metodo = por_c[0], "media", "histórico: modalidade e número batem com o PNCP"
        elif len(por_p) == 1 and not chave:
            destino, certeza, metodo = por_p[0], "media", "histórico: só o número do processo bate com o PNCP"
        elif chave:
            destino, certeza, metodo = f"tce:{chave}", "alta", "licitação citada no histórico, sem registro no PNCP"
            if destino not in novas:
                novas[destino] = {
                    "licitacao_id": destino, "origem": "historico_tce", "chave": chave, "ano": lic["ano"],
                    "modalidade": familia_modalidade(lic["modalidade"]), "modalidade_nome": lic["modalidade"],
                    "numero": lic["numero"], "processo": lic["processo"], "processo_ano": lic["ano_processo"],
                    "itens": 0, "itens_em_andamento": 0, "itens_com_resultado": 0}
        else:
            continue
        e["licitacao_id"] = destino
        marca = (e["ano"], e["orgao"], e["empenho"], destino)
        if marca not in vistos:
            vistos.add(marca)
            ligacoes.append({"origem_tipo": "empenho", "origem_id": f"{e['ano']}|{e['orgao']}|{e['empenho']}",
                             "destino_tipo": "licitacao", "destino_id": destino, "metodo": metodo, "certeza": certeza})
    return ligacoes, novas


def contratos(src, lics):
    linhas, ligs = [], []
    for rid, d in _ler(src, "pncp_contratos"):
        comp = d.get("controle_compra")
        linhas.append({
            "controle_pncp": d.get("controle_pncp"), "licitacao_id": comp if comp in lics else None,
            "numero": d.get("numero"), "processo": d.get("processo"), "fornecedor": d.get("pessoa"),
            "fornecedor_documento": d.get("fornecedor_documento"), "objeto": d.get("objeto"),
            "valor_global": d.get("valor_global"), "valor_inicial": d.get("valor_inicial"),
            "data_assinatura": d.get("data"), "vigencia_inicio": d.get("vigencia_inicio"),
            "vigencia_fim": d.get("vigencia_fim"), "id_registro": rid, "link": d.get("link")})
        if comp in lics:
            ligs.append({"origem_tipo": "licitacao", "origem_id": comp, "destino_tipo": "contrato",
                         "destino_id": d.get("controle_pncp"), "metodo": "PNCP: numeroControlePncpCompra do contrato",
                         "certeza": "alta"})
    return linhas, ligs


def itens(src, lics):
    linhas = []
    for rid, d in _ler(src, "pncp_itens"):
        linhas.append({"_ano": d.get("ano_compra"), "_seq": d.get("sequencial_compra"), "numero_item": d.get("numero_item"),
                       "descricao": d.get("descricao"), "quantidade": d.get("quantidade"), "unidade": d.get("unidade_medida"),
                       "valor_estimado": d.get("valor_total_estimado"), "valor_homologado": d.get("valor_total_homologado"),
                       "situacao": d.get("situacao_item"), "fornecedores": d.get("pessoa"),
                       "_tem_resultado": d.get("tem_resultado"), "id_registro": rid, "licitacao_id": None})
    # A compra do item é identificada por ano e sequencial, que estão no link da licitação do PNCP.
    por_seq = {}
    for c, l in lics.items():
        m = re.search(r"/editais/\d+/(\d{4})/(\d+)$", l.get("link") or "")
        if m:
            por_seq[(int(m[1]), int(m[2]))] = c
    for it in linhas:
        c = por_seq.get((_int(it.pop("_ano")), _int(it.pop("_seq"))))
        it["licitacao_id"] = c
        tem = it.pop("_tem_resultado")
        if c:
            l = lics[c]
            l["itens"] += 1
            l["itens_com_resultado"] += 1 if tem else 0
            l["itens_em_andamento"] += 1 if (it["situacao"] or "").lower() == "em andamento" else 0
    return linhas


def atas(src, lics, itens_):
    forn, hom = defaultdict(list), defaultdict(float)
    for it in itens_:
        if it["licitacao_id"]:
            for f in (it["fornecedores"] or "").split(" / "):
                if f and f not in forn[it["licitacao_id"]]:
                    forn[it["licitacao_id"]].append(f)
            if it["valor_homologado"] is not None:
                hom[it["licitacao_id"]] += it["valor_homologado"]
    linhas, ligs = [], []
    for rid, d in _ler(src, "pncp_atas"):
        comp = d.get("controle_compra")
        c = comp if comp in lics else None
        linhas.append({
            "controle_pncp": d.get("controle_pncp"), "licitacao_id": c, "numero": d.get("numero_ata"),
            "ano": d.get("ano_ata"), "objeto": d.get("objeto"), "vigencia_inicio": d.get("vigencia_inicio"),
            "vigencia_fim": d.get("vigencia_fim"), "cancelada": 1 if d.get("cancelado") else 0,
            "fornecedores_itens": " / ".join(forn.get(c, [])) or None,
            "valor_homologado_itens": round(hom[c], 2) if c in hom else None, "id_registro": rid, "link": d.get("link")})
        if c:
            ligs.append({"origem_tipo": "licitacao", "origem_id": c, "destino_tipo": "ata",
                         "destino_id": d.get("controle_pncp"), "metodo": "PNCP: numeroControlePNCPCompra da ata",
                         "certeza": "alta"})
    return linhas, ligs


def aditivos(src):
    return [{"controle_contrato": d.get("controle_contrato"), "numero_termo": d.get("numero_termo"),
             "tipo": d.get("tipo_termo"), "data": d.get("data"), "valor_acrescido": d.get("valor_acrescido"),
             "prazo_aditado_dias": d.get("prazo_aditado_dias"), "vigencia_fim": d.get("vigencia_fim"),
             "fornecedor": d.get("pessoa"), "objeto": d.get("objeto"), "id_registro": rid, "link": d.get("link")}
            for rid, d in _ler(src, "pncp_aditivos")]


_NUM = re.compile(r"(?<![\d./])(\d{1,3}(?:\.\d{3})+|\d{1,6})\s*/\s*(\d{4}|\d{2})(?![\d/])")


def numeros_do_texto(texto):
    out = set()
    for m in _NUM.finditer(texto or ""):
        if len(m[2]) == 4 and not m[2].startswith(("19", "20")):
            continue
        a = int(m[2])
        out.add(f"{int(m[1].replace('.', ''))}/{a + 2000 if a < 100 else a}")
    return sorted(out)


def documentos(src, lics):
    linhas, ligs = [], []
    por_proc = defaultdict(list)
    por_mod = defaultdict(list)
    for l in lics.values():
        if l.get("processo") is not None:
            por_proc[f"{l['processo']}/{l['processo_ano']}"].append(l["licitacao_id"])
        if l.get("chave"):
            ano, fam, num = l["chave"].split("|")
            por_mod[(fam, f"{num}/{ano}")].append(l["licitacao_id"])
    for rid, d in _ler(src, "prefeitura_diario"):
        texto = d.get("texto") or d.get("titulo")
        nums = numeros_do_texto(" ".join(str(x) for x in (texto, d.get("processo_ref"), d.get("modalidade_ref"),
                                                          d.get("contrato_ref")) if x))
        linhas.append({"id_registro": rid, "data": d.get("data"), "edicao": d.get("edicao"),
                       "categoria": d.get("categoria"), "subcategoria": d.get("subcategoria"), "texto": texto,
                       "numeros": " ".join(nums) or None, "processo_ref": d.get("processo_ref"),
                       "modalidade_ref": d.get("modalidade_ref"), "contrato_ref": d.get("contrato_ref"),
                       "link": d.get("link")})
        alvo = set()
        if d.get("modalidade_ref"):
            fam = familia_modalidade(d["modalidade_ref"])
            for n in numeros_do_texto(d["modalidade_ref"]):
                if len(por_mod.get((fam, n), [])) == 1:
                    alvo.add((por_mod[(fam, n)][0], "Diário: modalidade e número citados batem", "media"))
        if d.get("processo_ref"):
            for n in numeros_do_texto(d["processo_ref"]):
                if len(por_proc.get(n, [])) == 1:
                    alvo.add((por_proc[n][0], "Diário: número do processo citado bate", "media"))
        for destino, metodo, certeza in sorted(alvo):
            ligs.append({"origem_tipo": "documento", "origem_id": str(rid), "destino_tipo": "licitacao",
                         "destino_id": destino, "metodo": metodo, "certeza": certeza})
    return linhas, ligs


def receitas(src):
    out = []
    for rid, d in _ler(src, "tce_receitas"):
        comp = d.get("competencia") or ""
        out.append({"id_registro": rid, "ano": _int(comp[:4]), "mes": _int(comp[5:7]), "orgao": d.get("orgao"),
                    "fonte_recurso": d.get("fonte_recurso"), "codigo_aplicacao": d.get("codigo_aplicacao"),
                    "alinea": d.get("alinea"), "subalinea": d.get("subalinea"), "valor": d.get("valor")})
    return out


def dca(src):
    out = []
    for rid, d in _ler(src, "tesouro_dca"):
        conta = d.get("conta") or ""
        cod = conta.split(" ")[0]
        func = sub = None
        if d.get("anexo") == "DCA-Anexo I-E":
            if re.fullmatch(r"\d{2}", cod):
                func = cod
            elif re.fullmatch(r"\d{2}\.\d{3}", cod):
                func, sub = cod[:2], cod
        out.append({"id_registro": rid, "ano": d.get("ano"), "indicador": d.get("indicador"), "anexo": d.get("anexo"),
                    "coluna": d.get("coluna"), "conta": conta, "funcao_codigo": func, "subfuncao_codigo": sub,
                    "valor": d.get("medida")})
    return out


def repasses(src):
    out = []
    for fonte, prog in (("fnde_pnae", "PNAE"), ("fnde_pnate", "PNATE")):
        for rid, d in _ler(src, fonte):
            if str(d.get("indicador", "")).endswith("_total"):
                out.append({"id_registro": rid, "ano": _int(d.get("ano")), "programa": prog,
                            "valor": d.get("medida"), "ordens": _int(d.get("ordens"))})
    return out


def fornecedores(desp, contratos_):
    grupos = {}
    contr = Counter(c["fornecedor_documento"] for c in contratos_ if c["fornecedor_documento"])
    for e in desp:
        doc = e["fornecedor_documento"]
        fid = doc or f"nome:{(e['fornecedor'] or '').upper()}"
        g = grupos.setdefault(fid, {"fornecedor_id": fid, "documento": doc, "tipo": e["fornecedor_tipo"],
                                    "_nomes": Counter(), "pago_total": 0.0, "_anos": set()})
        if e["fornecedor"]:
            g["_nomes"][e["fornecedor"]] += 1
        if e["evento"] == "Valor Pago" and e["valor"] is not None:
            g["pago_total"] += e["valor"]
            g["_anos"].add(e["ano"])
    out = []
    for g in grupos.values():
        nomes = [n for n, _ in g.pop("_nomes").most_common()]
        g["nome"] = nomes[0] if nomes else None
        g["variacoes_nome"] = " | ".join(nomes[1:]) or None
        g["anos_com_pagamento"] = ",".join(str(a) for a in sorted(g.pop("_anos"))) or None
        g["pago_total"] = round(g["pago_total"], 2)
        g["contratos_pncp"] = contr.get(g["documento"], 0)
        out.append(g)
    return out


# ---------------------------------------------------------------- camada 3

def _status(a, b):
    if a is None or b is None:
        return "sem_dado", None
    dif = round(a - b, 2)
    base = max(abs(a), abs(b))
    return ("bate" if base == 0 or abs(dif) <= TOLERANCIA_CONCILIACAO * base else "nao_bate"), dif


SEM_INTRA = "substr(coalesce(elemento_codigo, ''), 3, 2) != '91'"


def conciliacoes(dst):
    out = []
    metodo_dca = ("Valor Pago do TCE no exercício, sem as despesas intraorçamentárias (elemento com modalidade 91, "
                  "como a contribuição patronal ao regime próprio, que a DCA lista à parte), somado por função ou "
                  "subfunção, contra a coluna Despesas Pagas do anexo I-E da DCA. Diferença de até "
                  f"{TOLERANCIA_CONCILIACAO:.0%} conta como bate; em 2025 as duas fontes batem ao centavo.")
    pagos_f = {(a, f): v for a, f, v in dst.execute(
        f"SELECT ano, funcao_codigo, ROUND(SUM(valor),2) FROM despesa_evento WHERE evento='Valor Pago' "
        f"AND funcao_codigo IS NOT NULL AND {SEM_INTRA} GROUP BY ano, funcao_codigo")}
    pagos_s = {(a, s): v for a, s, v in dst.execute(
        f"SELECT ano, subfuncao_codigo, ROUND(SUM(valor),2) FROM despesa_evento WHERE evento='Valor Pago' "
        f"AND subfuncao_codigo IS NOT NULL AND {SEM_INTRA} GROUP BY ano, subfuncao_codigo")}
    anos_tce = {a for (a,) in dst.execute("SELECT DISTINCT ano FROM despesa_evento")}
    for ano, func, sub, conta, valor in dst.execute(
            "SELECT ano, funcao_codigo, subfuncao_codigo, conta, valor FROM dca WHERE anexo='DCA-Anexo I-E' "
            "AND coluna='Despesas Pagas' AND funcao_codigo IS NOT NULL").fetchall():
        if ano not in anos_tce:
            continue
        tce = pagos_s.get((ano, sub), 0.0) if sub else pagos_f.get((ano, func), 0.0)
        st, dif = _status(tce, valor)
        out.append({"tipo": "tce_x_dca_" + ("subfuncao" if sub else "funcao"), "ano": ano, "chave": sub or func,
                    "descricao": f"Pago em {conta}: TCE x DCA", "fonte_a": "TCE-SP (Valor Pago)", "valor_a": tce,
                    "fonte_b": "DCA anexo I-E (Despesas Pagas)", "valor_b": valor, "diferenca": dif, "status": st,
                    "metodo": metodo_dca})
    # Subfunções que a DCA esconde em "Demais Subfunções": mostra o valor do TCE e a linha agregada da DCA.
    totais = {(a, intra): v for a, intra, v in dst.execute(
        "SELECT ano, substr(coalesce(elemento_codigo, ''), 3, 2) = '91', ROUND(SUM(valor),2) FROM despesa_evento "
        "WHERE evento='Valor Pago' GROUP BY 1, 2")}
    for ano, ind, valor in dst.execute(
            "SELECT ano, indicador, valor FROM dca WHERE indicador IN ('despesas_exceto_intra', 'despesas_intra') "
            "AND coluna='Despesas Pagas'").fetchall():
        if ano not in anos_tce:
            continue
        intra = ind == "despesas_intra"
        tce = totais.get((ano, int(intra)), 0.0)
        st, dif = _status(tce, valor)
        out.append({"tipo": "tce_x_dca_total", "ano": ano, "chave": "intraorcamentarias" if intra else "exceto_intra",
                    "descricao": "Pago total " + ("intraorçamentário" if intra else "exceto intraorçamentário")
                                 + ": TCE x DCA", "fonte_a": "TCE-SP (Valor Pago)", "valor_a": tce,
                    "fonte_b": "DCA anexo I-E (Despesas Pagas)", "valor_b": valor, "diferenca": dif, "status": st,
                    "metodo": metodo_dca})
    for ano, ind, valor in dst.execute(
            "SELECT ano, indicador, valor FROM dca WHERE indicador LIKE 'funcao%demais_subfuncoes' "
            "AND coluna='Despesas Pagas'").fetchall():
        func = ind.split("_")[1]
        if ano not in anos_tce:
            continue
        listadas = {s for (s,) in dst.execute(
            "SELECT subfuncao_codigo FROM dca WHERE ano=? AND funcao_codigo=? AND subfuncao_codigo IS NOT NULL "
            "AND coluna='Despesas Pagas'", (ano, func))}
        tce = round(sum(v for (a, s), v in pagos_s.items() if a == ano and s.startswith(func + ".") and s not in listadas), 2)
        st, dif = _status(tce, valor)
        out.append({"tipo": "tce_x_dca_demais_subfuncoes", "ano": ano, "chave": f"{func}.demais",
                    "descricao": f"Função {func}, subfunções que a DCA não lista (ex.: 12.306 Alimentação): TCE x DCA",
                    "fonte_a": "TCE-SP (Valor Pago, subfunções não listadas na DCA)", "valor_a": tce,
                    "fonte_b": "DCA anexo I-E (Demais Subfunções)", "valor_b": valor, "diferenca": dif,
                    "status": st, "metodo": metodo_dca})
    # Merenda: o gasto pago na subfunção 12.306 ao lado do repasse do PNAE. Não é para bater.
    for ano, valor in dst.execute("SELECT ano, valor FROM repasse WHERE programa='PNAE'").fetchall():
        if ano not in anos_tce:
            continue
        tce = pagos_s.get((ano, "12.306"))
        out.append({"tipo": "pnae_x_alimentacao", "ano": ano, "chave": "12.306",
                    "descricao": "Pago em Alimentação e Nutrição (12.306, todas as fontes) x repasse federal do PNAE",
                    "fonte_a": "TCE-SP (Valor Pago, subfunção 12.306)", "valor_a": tce,
                    "fonte_b": "FNDE (repasses do PNAE)", "valor_b": valor,
                    "diferenca": round(tce - valor, 2) if tce is not None and valor is not None else None,
                    "status": "informativo" if tce is not None and valor is not None else "sem_dado",
                    "metodo": "Não é para bater: o PNAE é só a parte federal, a Prefeitura completa com recurso "
                              "próprio, e o repasse de um ano pode ser gasto no seguinte. A diferença mostra quanto "
                              "saiu de outras fontes."})
    # Pagamentos ligados a licitações do PNCP x valor homologado da licitação.
    for lid, chave, hom, pago in dst.execute(
            "SELECT l.licitacao_id, l.chave, l.valor_homologado, ROUND(SUM(d.valor),2) FROM licitacao l "
            "JOIN despesa_evento d ON d.licitacao_id = l.licitacao_id AND d.evento='Valor Pago' "
            "WHERE l.origem='pncp' GROUP BY l.licitacao_id").fetchall():
        status = "sem_dado" if hom is None else ("nao_bate" if pago > hom * (1 + TOLERANCIA_CONCILIACAO) else "bate")
        out.append({"tipo": "pago_x_homologado", "ano": int(chave.split("|")[0]) if chave else None, "chave": lid,
                    "descricao": f"Pago (TCE, ligado pelo histórico) x homologado no PNCP · {chave}",
                    "fonte_a": "TCE-SP (Valor Pago, todos os anos)", "valor_a": pago,
                    "fonte_b": "PNCP (valor homologado)", "valor_b": hom,
                    "diferenca": round(pago - hom, 2) if hom is not None else None, "status": status,
                    "metodo": "Bate quando o pago não passa do homologado (registro de preços pode ser usado em "
                              "parte, então pagar menos é normal). Pagar mais pode ser aditivo ou ligação errada."})
    return out


def alertas(dst, hoje):
    out = []
    limite = (hoje - dt.timedelta(days=DIAS_SEM_RESULTADO)).isoformat()
    for lid, chave, objeto, enc, n, andamento, link in dst.execute(
            "SELECT licitacao_id, chave, objeto, encerramento_propostas, itens, itens_em_andamento, link "
            "FROM licitacao WHERE origem='pncp' AND situacao LIKE 'Divulgada%' AND itens > 0 "
            "AND itens_com_resultado = 0 AND itens_em_andamento = itens AND encerramento_propostas IS NOT NULL "
            "AND substr(encerramento_propostas, 1, 10) < ?", (limite,)).fetchall():
        dias = (hoje - dt.date.fromisoformat(enc[:10])).days
        out.append({"tipo": "licitacao_sem_resultado", "ano": int(chave.split("|")[0]) if chave else None,
                    "referencia_tipo": "licitacao", "referencia_id": lid,
                    "titulo": f"{chave}: propostas encerradas há {dias} dias e nenhum item com resultado",
                    "valor": None,
                    "regra": f"situação Divulgada no PNCP, todos os {n} itens Em andamento e sem resultado, "
                             f"encerramento das propostas há mais de {DIAS_SEM_RESULTADO} dias",
                    "prova": "a compra não tem resultado publicado no PNCP",
                    "nao_prova": "que a compra parou: o órgão pode só não ter atualizado o PNCP; confira no Diário Oficial",
                    "link": link})
    for ano, orgao, emp, forn, lid, chave, pago in dst.execute(
            "SELECT e.ano, e.orgao, e.empenho, e.fornecedor, e.licitacao_id, l.chave, e.pago FROM empenho e "
            "JOIN licitacao l ON l.licitacao_id = e.licitacao_id "
            "WHERE e.pago > 0 AND l.ano IS NOT NULL AND e.ano - l.ano >= ?", (ANOS_LICITACAO_ANTIGA,)).fetchall():
        out.append({"tipo": "pagamento_licitacao_antiga", "ano": ano, "referencia_tipo": "empenho",
                    "referencia_id": f"{ano}|{orgao}|{emp}",
                    "titulo": f"Empenho {emp} ({forn}) pago em {ano} com base na licitação {chave}",
                    "valor": pago,
                    "regra": f"licitação citada no histórico do empenho é de {ANOS_LICITACAO_ANTIGA} ou mais anos antes",
                    "prova": "o histórico do empenho cita uma licitação antiga",
                    "nao_prova": "irregularidade: contratos de serviço contínuo podem durar anos com prorrogações",
                    "link": None})
    for ata, lid, fim, chave, ano, n, empenhado, pago, forns, primeiro, ultimo in dst.execute(
            "SELECT a.controle_pncp, a.licitacao_id, a.vigencia_fim, l.chave, e.ano, COUNT(*), "
            "ROUND(SUM(e.empenhado + e.reforco - e.anulado), 2), ROUND(SUM(e.pago), 2), "
            "GROUP_CONCAT(DISTINCT e.fornecedor), MIN(e.primeira_data), MAX(e.primeira_data) "
            "FROM ata a JOIN licitacao l ON l.licitacao_id = a.licitacao_id "
            "JOIN empenho e ON e.licitacao_id = a.licitacao_id "
            "WHERE a.cancelada = 0 AND a.vigencia_fim IS NOT NULL AND e.primeira_data > a.vigencia_fim "
            "AND (SELECT COUNT(*) FROM ata a2 WHERE a2.licitacao_id = a.licitacao_id AND a2.cancelada = 0) = 1 "
            "GROUP BY a.controle_pncp, e.ano").fetchall():
        out.append({"tipo": "empenho_depois_do_fim_da_ata", "ano": ano, "referencia_tipo": "ata",
                    "referencia_id": ata,
                    "titulo": f"{n} empenhos de {primeiro} a {ultimo} citam a licitação {chave}, cuja ata terminou em {fim}",
                    "valor": empenhado,
                    "regra": "empenho cuja licitação citada no histórico tem uma única ata de registro de preços, "
                             "emitido depois do fim da vigência dessa ata no PNCP (um alerta por ata e ano)",
                    "prova": f"há empenhos emitidos depois do fim da vigência registrada no PNCP ({forns}; pago "
                             f"até agora {pago:,.2f})",
                    "nao_prova": "irregularidade: a ata pode ter sido prorrogada sem atualização no PNCP, ou o "
                                 "empenho pode se apoiar em contrato assinado durante a vigência",
                    "link": None})
    for doc, nome, ano, pago in dst.execute(
            "SELECT d.fornecedor_documento, MAX(d.fornecedor), d.ano, ROUND(SUM(d.valor),2) FROM despesa_evento d "
            "WHERE d.evento='Valor Pago' AND d.fornecedor_tipo='PJ' AND d.fornecedor_documento IS NOT NULL "
            "AND (d.elemento_codigo LIKE '3390%' OR d.elemento_codigo LIKE '4490%') "
            "AND d.modalidade_licitacao NOT LIKE 'OUTROS%' "
            "GROUP BY d.fornecedor_documento, d.ano HAVING SUM(d.valor) >= 50000 "
            "AND COUNT(d.licitacao_id) = 0").fetchall():
        tem = dst.execute("SELECT 1 FROM contrato WHERE fornecedor_documento = ? LIMIT 1", (doc,)).fetchone()
        tem = tem or dst.execute("SELECT 1 FROM item WHERE fornecedores LIKE ? LIMIT 1", (f"%{nome}%",)).fetchone()
        if tem:
            continue
        out.append({"tipo": "fornecedor_sem_contrato_publicado", "ano": ano, "referencia_tipo": "fornecedor",
                    "referencia_id": doc, "titulo": f"{nome} recebeu {pago:,.2f} em {ano} sem contrato ou item no PNCP",
                    "valor": pago,
                    "regra": "pessoa jurídica, pagamentos de material, serviço ou obra (elementos 3390 e 4490) com "
                             "modalidade informada ao TCE, R$ 50 mil ou mais no ano, nenhum histórico de empenho "
                             "citando licitação e nenhum contrato ou item vencido no PNCP com esse CNPJ ou nome",
                    "prova": "não há contrato nem item com esse fornecedor no PNCP coletado pelo acervo",
                    "nao_prova": "falta de contrato: o PNCP só é obrigatório desde 2021-2023 e compras antigas, "
                                 "atas e empenhos com força de contrato podem estar só no Diário Oficial",
                    "link": None})
    for ctrl, forn, doc, data, lid in dst.execute(
            "SELECT c.controle_pncp, c.fornecedor, c.fornecedor_documento, c.data_assinatura, c.licitacao_id "
            "FROM contrato c JOIN licitacao l ON l.licitacao_id = c.licitacao_id "
            "WHERE l.modalidade = 'DISPENSA' AND (lower(l.objeto) LIKE '%emergenc%' OR lower(l.modalidade_nome) LIKE '%emergenc%') "
            "AND c.fornecedor_documento IS NOT NULL").fetchall():
        ant = dst.execute(
            "SELECT controle_pncp, vigencia_fim FROM contrato WHERE fornecedor_documento = ? AND controle_pncp != ? "
            "AND vigencia_fim IS NOT NULL AND vigencia_fim <= ? AND vigencia_fim >= date(?, '-180 days') "
            "ORDER BY vigencia_fim DESC LIMIT 1", (doc, ctrl, data, data)).fetchone()
        if not ant:
            continue
        out.append({"tipo": "emergencial_apos_contrato_vencido", "ano": _int((data or "")[:4]),
                    "referencia_tipo": "contrato", "referencia_id": ctrl,
                    "titulo": f"Contratação emergencial de {forn} em {data}, depois do fim do contrato {ant[0]} ({ant[1]})",
                    "valor": None,
                    "regra": "dispensa com 'emergência' no objeto, mesmo fornecedor de um contrato que venceu até 180 dias antes",
                    "prova": "o mesmo fornecedor foi contratado por emergência logo depois de um contrato acabar",
                    "nao_prova": "que a emergência foi criada pela falta de planejamento: pode haver licitação em andamento",
                    "link": None})
    return out


# ---------------------------------------------------------------- geração

def gerar(origem=None, destino=None, hoje=None, *, com_analises=False):
    """Gera o banco público. Devolve o resumo (também gravado em meta)."""
    from .analises import BRASILIA
    hoje = hoje or dt.datetime.now(BRASILIA).date()
    destino = Path(destino) if destino else arquivo()
    destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = destino.with_suffix(".tmp")
    gz = destino.with_name(destino.name + ".gz")
    gz_tmp = gz.with_suffix(".gz.tmp")
    temporarios = [tmp, gz_tmp]
    if tmp.exists():
        tmp.unlink()
    src = origem if origem is not None else banco.conectar(somente_leitura=True)
    dst = sqlite3.connect(tmp)
    try:
        dst.execute("PRAGMA journal_mode=OFF")
        dst.execute("PRAGMA synchronous=OFF")
        _criar(dst)
        if origem is None:
            src.execute("BEGIN")
        ultima = src.execute("SELECT id, hash, inicio FROM execucoes ORDER BY id DESC LIMIT 1").fetchone()
        cobertura, pagamentos, controle = resumos.series(src)
        _inserir(dst, "cobertura", cobertura)
        _inserir(dst, "pagamento_mensal", pagamentos)
        totais = {(m, o): v for m, o, v in dst.execute(
            "SELECT mes,orgao,SUM(centavos) FROM pagamento_mensal GROUP BY mes,orgao")}
        if totais != dict(controle):
            raise ValueError("Pagamentos mensais divergentes por órgão")
        del pagamentos, cobertura
        desp = despesas(src)
        lics = licitacoes_pncp(src)
        lig_desp, novas = ligar_despesas(desp, lics)
        itens_ = itens(src, lics)
        contr, lig_c = contratos(src, lics)
        atas_, lig_a = atas(src, lics, itens_)
        todas = {**lics, **novas}
        docs, lig_d = documentos(src, todas)
        emps = empenhos(desp)
        for l in todas.values():
            l.setdefault("empenhado", None)
            l.setdefault("pago", None)
        soma_lic = defaultdict(Counter)
        for e in desp:
            if e["licitacao_id"] and e["valor"] is not None:
                soma_lic[e["licitacao_id"]][e["evento"]] += e["valor"]
        for lid, s in soma_lic.items():
            todas[lid]["empenhado"] = round(s["Empenhado"] + s["Reforço"] - s["Anulação"], 2)
            todas[lid]["pago"] = round(s["Valor Pago"], 2)
        _inserir(dst, "despesa_evento", desp)
        _inserir(dst, "empenho", emps)
        _inserir(dst, "licitacao", todas.values())
        _inserir(dst, "item", itens_)
        _inserir(dst, "contrato", contr)
        _inserir(dst, "ata", atas_)
        termos = aditivos(src)
        _inserir(dst, "aditivo", termos)
        _inserir(dst, "ficha", resumos.fichas(todas, desp, lig_desp, contr, atas_, termos, TOLERANCIA_CONCILIACAO))
        _inserir(dst, "documento", docs)
        _inserir(dst, "receita", receitas(src))
        _inserir(dst, "dca", dca(src))
        _inserir(dst, "repasse", repasses(src))
        _inserir(dst, "fornecedor", fornecedores(desp, contr))
        _inserir(dst, "ligacao", lig_desp + lig_c + lig_a + lig_d)
        for sql in INDICES:
            dst.execute(sql)
        conc = conciliacoes(dst)
        _inserir(dst, "conciliacao", conc)
        alts = alertas(dst, hoje)
        _inserir(dst, "alerta", alts)
        fts = True
        try:
            dst.execute("CREATE VIRTUAL TABLE documento_fts USING fts5(texto, numeros, content='documento', "
                        "content_rowid='rowid', tokenize='unicode61 remove_diacritics 2')")
            dst.execute("INSERT INTO documento_fts(rowid, texto, numeros) SELECT rowid, texto, numeros FROM documento")
        except sqlite3.OperationalError:
            fts = False         # SQLite sem FTS5: a busca do Diário segue pela coluna texto com LIKE
        contagem = {t: dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABELAS if t != "meta"}
        anos_desp = [a for (a,) in dst.execute("SELECT DISTINCT ano FROM despesa_evento ORDER BY ano")]
        meta = {
            "gerado_em": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "data_referencia": hoje.isoformat(),
            "versao_esquema": VERSAO_ESQUEMA,
            "execucao_id": ultima[0] if ultima else None, "selo_execucao": ultima[1] if ultima else None,
            "execucao_inicio": ultima[2] if ultima else None,
            "anos_despesa_detalhada": anos_desp, "busca_texto_fts5": fts, "linhas": contagem,
            "conciliacoes_por_status": dict(Counter(c["status"] for c in conc)),
            "alertas_por_tipo": dict(Counter(a["tipo"] for a in alts)),
        }
        dst.executemany("INSERT INTO meta VALUES (?, ?)",
                        [(k, json.dumps(v, ensure_ascii=False)) for k, v in meta.items()])
        dst.commit()
        dst.execute("VACUUM")
        if com_analises:
            del desp, emps, itens_, docs, lics, todas, novas, contr, atas_, termos, lig_desp, lig_d
            from . import prontos
            analitico = destino.parent / (prontos.BANCO + ".tmp")
            pacote = analitico.with_suffix(".zip.tmp")
            temporarios.extend((analitico, pacote))
            analitico.unlink(missing_ok=True)
            resumo = prontos.preparar(src, dst, analitico, hoje, meta)
            print("Análises prontas", resumo["paginas"], flush=True)
        dst.close()
        dst = None
        # Concluir a compressão e as conferências antes de substituir o primeiro arquivo.
        with open(tmp, "rb") as f, gzip.open(gz_tmp, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g, 1 << 20)
        meta["sha256_sqlite"] = _sha256(tmp)
        meta["sha256_gz"] = _sha256(gz_tmp)
        meta["bytes_sqlite"], meta["bytes_gz"] = tmp.stat().st_size, gz_tmp.stat().st_size
        if com_analises:
            meta["sha256_analises"] = _sha256(analitico)
            meta["sha256_zip"] = _sha256(pacote)
            meta["bytes_analises"] = analitico.stat().st_size
            meta["bytes_zip"] = pacote.stat().st_size
        manifesto = destino.parent / "meta.json"
        # A presença do manifesto temporário sinaliza troca interrompida para --se-mudou.
        temporario = manifesto.with_suffix(".json.tmp")
        temporario.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, destino)
        os.replace(gz_tmp, gz)
        if com_analises:
            os.replace(pacote, destino.parent / prontos.PACOTE)
            os.replace(analitico, destino.parent / prontos.BANCO)
        os.replace(temporario, manifesto)
        return meta
    finally:
        if dst is not None:
            dst.close()
        if origem is None:
            src.close()
        for caminho in temporarios:
            caminho.unlink(missing_ok=True)


def _sha256(caminho):
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


def publicacao_atual(hoje):
    """Só reaproveita uma publicação completa, do mesmo dia de referência e sem novos eventos."""
    from . import prontos
    raiz = pasta()
    try:
        if (raiz / "meta.json.tmp").exists():
            return False
        meta = json.loads((raiz / "meta.json").read_text(encoding="utf-8"))
        if meta["data_referencia"] != hoje.isoformat() or meta["versao_esquema"] != VERSAO_ESQUEMA:
            return False
        for nome, campo in ((NOME_ARQUIVO, "bytes_sqlite"), (NOME_ARQUIVO + ".gz", "bytes_gz"),
                            (prontos.BANCO, "bytes_analises"), (prontos.PACOTE, "bytes_zip")):
            caminho = raiz / nome
            if not caminho.is_file() or not meta[campo] or caminho.stat().st_size != meta[campo]:
                return False
        anterior = prontos.abrir(raiz)
        if anterior is None:
            return False
        try:
            linha = anterior.execute("SELECT dados FROM catalogo").fetchone()
            if not linha:
                return False
            info = json.loads(linha[0])
        finally:
            anterior.close()
        if any(info[k] != meta[k] for k in ("gerado_em", "execucao_id", "selo_execucao")):
            return False
        ultimo = info["ultimo_evento"]
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError):
        return False
    src = banco.conectar(somente_leitura=True)
    try:
        return src.execute("SELECT max(id) FROM eventos").fetchone()[0] == ultimo
    finally:
        src.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--destino", help="arquivo de saída (padrão: dados/publico/acervo-publico.sqlite)")
    ap.add_argument("--se-mudou", action="store_true", help="pula a publicação se não houve eventos novos no dia")
    a = ap.parse_args(argv)
    if a.se_mudou and not a.destino:
        from .analises import BRASILIA
        if publicacao_atual(dt.datetime.now(BRASILIA).date()):
            return 0
    inicio = dt.datetime.now()
    meta = gerar(destino=a.destino, com_analises=True)
    print(f"[{inicio:%Y-%m-%d %H:%M:%S}] banco público gerado em {(dt.datetime.now() - inicio).seconds} s: "
          f"{json.dumps(meta['linhas'], ensure_ascii=False)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
