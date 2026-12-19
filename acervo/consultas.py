"""Consultas sobre o banco público (acervo/publico.py): /api/gastos, /api/sql e o dicionário de dados.

O banco público é aberto só para leitura, um por pedido, e a consulta SQL livre passa por um autorizador
que aceita apenas SELECT (sem PRAGMA, ATTACH, escrita ou criação de nada), com tempo e linhas limitados.
"""
import json
import re
import sqlite3
import threading
import time

from . import publico

SQL_MAX_CARACTERES = 5000
SQL_MAX_LINHAS = 5000
SQL_MAX_S = 10
SQL_SIMULTANEAS = 2
_VAGAS_SQL = threading.BoundedSemaphore(SQL_SIMULTANEAS)
EVENTOS = ("Empenhado", "Reforço", "Anulação", "Valor Liquidado", "Valor Pago")

PERMITIDAS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
              getattr(sqlite3, "SQLITE_RECURSIVE", 33)}


class SemBancoPublico(Exception):
    pass


class Ocupado(Exception):
    pass


def abrir():
    caminho = publico.arquivo()
    if not caminho.exists():
        raise SemBancoPublico("o banco público ainda não foi gerado neste servidor (python3 -m acervo.publico)")
    con = sqlite3.connect(f"file:{caminho.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def meta(con):
    return {k: json.loads(v) for k, v in con.execute("SELECT chave, valor FROM meta")}


# ---------------------------------------------------------------- /api/gastos

FILTROS_GASTOS = {
    "subfuncao": ("subfuncao_codigo", r"\d{2}\.\d{3}", "função.subfunção, ex.: 12.306"),
    "funcao": ("funcao_codigo", r"\d{2}", "função com 2 dígitos, ex.: 12"),
    "programa": ("programa_codigo", r"[\w.]{1,10}", "código do programa"),
    "acao": ("acao_codigo", r"[\w.]{1,10}", "código da ação"),
    "elemento": ("elemento_codigo", r"\d{1,8}", "início do código da natureza, ex.: 3390 ou 33903005"),
    "fonte_recurso": ("fonte_recurso", r".{2,80}", "nome da fonte de recurso, ex.: TESOURO"),
    "fornecedor": ("fornecedor_documento", r"[\d./*-]{4,20}", "CNPJ (com ou sem pontuação)"),
    "orgao": ("orgao", r".{2,80}", "parte do nome do órgão, ex.: CAMARA"),
}


def _filtros_gastos(p):
    w, a, usados = [], [], {}
    for nome, (col, padrao, explica) in FILTROS_GASTOS.items():
        v = (p.get(nome) or "").strip()
        if not v:
            continue
        if not re.fullmatch(padrao, v):
            raise ValueError(f"{nome} inválido: {v!r}. Use {explica}")
        usados[nome] = v
        if nome == "elemento":
            w.append(f"{col} LIKE ?"); a.append(v + "%")
        elif nome == "fornecedor":
            dig = re.sub(r"\D", "", v)
            if len(dig) == 14:
                v = f"{dig[:2]}.{dig[2:5]}.{dig[5:8]}/{dig[8:12]}-{dig[12:]}"
            w.append(f"{col} = ?"); a.append(v)
        elif nome == "orgao":
            w.append(f"{col} LIKE ?"); a.append(f"%{v}%")
        elif nome == "fonte_recurso":
            w.append(f"{col} LIKE ?"); a.append(f"%{v}%")
        else:
            w.append(f"{col} = ?"); a.append(v)
    return w, a, usados


def gastos(con, p):
    anos = [r[0] for r in con.execute("SELECT DISTINCT ano FROM despesa_evento ORDER BY ano")]
    if not anos:
        raise SemBancoPublico("o banco público ainda não tem despesas detalhadas (coleta tce_despesas_detalhe)")
    ano = p.get("ano") or str(anos[-1])
    if not re.fullmatch(r"\d{4}", ano):
        raise ValueError("ano inválido: use AAAA")
    ano = int(ano)
    w, a, usados = _filtros_gastos(p)
    where = " AND ".join(["ano = ?", *w])
    args = [ano, *a]
    etapas = {e: v for e, v in con.execute(
        f"SELECT evento, ROUND(SUM(valor), 2) FROM despesa_evento WHERE {where} GROUP BY evento", args)}
    pago_where, pago_args = where + " AND evento = 'Valor Pago'", args

    def grupo(expr, extra="", limite=50):
        sql = (f"SELECT {expr} AS grupo{extra}, COUNT(*) AS pagamentos, ROUND(SUM(valor), 2) AS pago "
               f"FROM despesa_evento WHERE {pago_where} GROUP BY grupo ORDER BY pago DESC")
        linhas = [dict(r) for r in con.execute(sql + " LIMIT ?", [*pago_args, limite])]
        total = con.execute(f"SELECT COUNT(*) FROM ({sql})", pago_args).fetchone()[0]
        return {"total_grupos": total, "truncado": total > len(linhas), "grupos": linhas}

    por_licitacao = grupo("licitacao_id")
    for g in por_licitacao["grupos"]:
        if g["grupo"]:
            l = con.execute("SELECT chave, origem, modalidade_nome, objeto, valor_homologado, link FROM licitacao "
                            "WHERE licitacao_id = ?", (g["grupo"],)).fetchone()
            g.update(dict(l) if l else {})
        else:
            g["observacao"] = "pagamentos cujo histórico não cita licitação"
    chave_conc = usados.get("subfuncao") or usados.get("funcao")
    conferencia = []
    if chave_conc and set(usados) <= {"subfuncao", "funcao"}:
        conferencia = [dict(r) for r in con.execute(
            "SELECT tipo, descricao, fonte_a, valor_a, fonte_b, valor_b, diferenca, status, metodo FROM conciliacao "
            "WHERE ano = ? AND (chave = ? OR (tipo = 'tce_x_dca_demais_subfuncoes' AND chave = ?))",
            (ano, chave_conc, (chave_conc[:2] + ".demais") if "." in chave_conc else None))]
        if conferencia and any(c["tipo"] == "tce_x_dca_demais_subfuncoes" for c in conferencia):
            conferencia.append({"observacao": f"a DCA não lista a subfunção {chave_conc} separada: ela está somada na "
                                              "linha 'Demais Subfunções' da função, comparada aqui com todas as "
                                              "subfunções que a DCA não lista"})
    repasse = None
    if usados.get("subfuncao") == "12.306" or (usados.get("funcao") == "12" and not usados.get("subfuncao")):
        r = con.execute("SELECT valor, ordens, id_registro FROM repasse WHERE programa = 'PNAE' AND ano = ?", (ano,)).fetchone()
        repasse = {"programa": "PNAE (merenda, repasse federal do FNDE)", "valor": r["valor"] if r else None,
                   "ordens": r["ordens"] if r else None, "id_registro": r["id_registro"] if r else None,
                   "observacao": "repasse federal do ano; não é para bater com o pago (a Prefeitura completa com "
                                 "recurso próprio e o repasse pode ser gasto depois)"}
    nomes = con.execute(f"SELECT MAX(funcao), MAX(subfuncao) FROM despesa_evento WHERE {where}", args).fetchone()
    m = meta(con)
    return {
        "ano": ano, "anos_disponiveis": anos, "filtros": usados,
        "funcao": nomes[0] if usados.get("funcao") or usados.get("subfuncao") else None,
        "subfuncao": nomes[1] if usados.get("subfuncao") else None,
        "pago": etapas.get("Valor Pago"),
        "empenhado_liquido": (round((etapas.get("Empenhado") or 0) + (etapas.get("Reforço") or 0)
                                    - (etapas.get("Anulação") or 0), 2) if etapas else None),
        "liquidado": etapas.get("Valor Liquidado"), "etapas": {e: etapas.get(e) for e in EVENTOS},
        "por_fornecedor": grupo("fornecedor_documento", ", MAX(fornecedor) AS nome"),
        "por_licitacao": por_licitacao,
        "por_fonte_recurso": grupo("fonte_recurso"),
        "por_acao": grupo("acao_codigo", ", MAX(acao) AS nome"),
        "por_elemento": grupo("elemento_codigo", ", MAX(elemento) AS nome"),
        "por_mes": [dict(r) for r in con.execute(
            f"SELECT mes, ROUND(SUM(valor), 2) AS pago FROM despesa_evento WHERE {pago_where} GROUP BY mes ORDER BY mes",
            pago_args)],
        "conferencia_dca": conferencia, "repasse_federal": repasse,
        "metodo": "Soma de Valor Pago do arquivo anual do TCE-SP (tce_despesas_detalhe) no exercício, com os filtros. "
                  "empenhado_liquido = Empenhado + Reforço - Anulação. As etapas nunca se somam entre si. "
                  "por_licitacao usa a licitação citada no histórico do empenho (tabela ligacao diz o método e a "
                  "certeza). conferencia_dca compara com o anexo I-E da DCA sem as despesas intraorçamentárias.",
        "base": {"banco_publico_gerado_em": m.get("gerado_em"), "execucao": m.get("execucao_id"),
                 "selo": m.get("selo_execucao")},
        "para_conferir": "/api/sql?q=" + "SELECT * FROM despesa_evento WHERE ano=" + str(ano) + " AND evento='Valor Pago'"
                         + "".join(f" AND {FILTROS_GASTOS[k][0]}='{v}'" for k, v in usados.items()
                                   if k in ("subfuncao", "funcao")) + " LIMIT 100",
    }


# ---------------------------------------------------------------- /api/sql

# Funções que só servem para gastar memória numa consulta pública.
FUNCOES_NEGADAS = {"randomblob", "zeroblob", "load_extension", "fts3_tokenizer"}
TEXTO_MAX = 1_000_000       # maior texto ou blob que uma consulta pode montar


def _autorizar(acao, arg1, arg2, *_):
    if acao == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in FUNCOES_NEGADAS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if acao in PERMITIDAS else sqlite3.SQLITE_DENY


def executar_sql(q):
    """Roda uma consulta só de leitura. Devolve colunas, linhas e se foi cortada."""
    q = (q or "").strip().rstrip(";").strip()
    if not q:
        raise ValueError("passe a consulta em q, por exemplo q=SELECT * FROM meta")
    if len(q) > SQL_MAX_CARACTERES:
        raise ValueError(f"consulta longa demais: até {SQL_MAX_CARACTERES} caracteres")
    if ";" in q:
        raise ValueError("uma consulta por vez (sem ';' no meio)")
    if not _VAGAS_SQL.acquire(blocking=False):
        raise Ocupado(f"já há {SQL_SIMULTANEAS} consultas SQL rodando; tente de novo em instantes")
    con = None
    try:
        con = abrir()
        if hasattr(con, "setlimit"):                        # Python 3.11+
            con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, TEXTO_MAX)
        con.set_authorizer(_autorizar)
        limite = time.monotonic() + SQL_MAX_S
        con.set_progress_handler(lambda: time.monotonic() > limite, 10000)
        inicio = time.monotonic()
        try:
            cur = con.execute(q)
            linhas = cur.fetchmany(SQL_MAX_LINHAS + 1)
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "interrupt" in msg:
                raise ValueError(f"a consulta passou de {SQL_MAX_S} s; use filtros, índices (ano, evento, "
                                 "subfuncao_codigo) ou LIMIT") from None
            if "not authorized" in msg or "prohibited" in msg:
                raise ValueError("só consultas SELECT são aceitas (sem PRAGMA, ATTACH, escrita ou criação) e as funções "
                                 "randomblob e zeroblob são bloqueadas") from None
            raise ValueError(f"erro no SQL: {msg}") from None
        colunas = [d[0] for d in cur.description or []]
        return {"colunas": colunas, "linhas": [list(l) for l in linhas[:SQL_MAX_LINHAS]],
                "truncado": len(linhas) > SQL_MAX_LINHAS, "limite_linhas": SQL_MAX_LINHAS,
                "segundos": round(time.monotonic() - inicio, 3)}
    finally:
        if con is not None:
            con.close()
        _VAGAS_SQL.release()


# ---------------------------------------------------------------- dicionário

EXEMPLOS = [
    ("Quanto se gastou com merenda (subfunção 12.306) em 2025",
     "SELECT ROUND(SUM(valor),2) AS pago FROM despesa_evento WHERE ano=2025 AND evento='Valor Pago' "
     "AND subfuncao_codigo='12.306'"),
    ("Merenda 2025 por fornecedor",
     "SELECT fornecedor, fornecedor_documento, ROUND(SUM(valor),2) AS pago FROM despesa_evento WHERE ano=2025 "
     "AND evento='Valor Pago' AND subfuncao_codigo='12.306' GROUP BY fornecedor_documento ORDER BY pago DESC"),
    ("Gasto pago por subfunção em 2025",
     "SELECT subfuncao_codigo, subfuncao, ROUND(SUM(valor),2) AS pago FROM despesa_evento WHERE ano=2025 "
     "AND evento='Valor Pago' GROUP BY subfuncao_codigo ORDER BY pago DESC"),
    ("Pagamentos de cada licitação (estimado, homologado e pago)",
     "SELECT l.chave, l.objeto, l.valor_estimado, l.valor_homologado, l.pago FROM licitacao l WHERE l.pago > 0 "
     "ORDER BY l.pago DESC LIMIT 50"),
    ("Conferência TCE x DCA",
     "SELECT tipo, ano, chave, valor_a, valor_b, diferenca, status FROM conciliacao WHERE tipo LIKE 'tce_x_dca%' "
     "ORDER BY ano DESC, chave"),
    ("Alertas com a regra e o que provam",
     "SELECT tipo, ano, titulo, valor, prova, nao_prova FROM alerta ORDER BY ano DESC, valor DESC"),
    ("Matérias do Diário que citam o processo 83/2021",
     "SELECT data, categoria, texto, link FROM documento WHERE ' ' || numeros || ' ' LIKE '% 83/2021 %'"),
]


def dicionario(con=None, *, prefixo=""):
    out = {"tabelas": {n: {"descricao": d, "colunas": c} for n, (d, c) in publico.TABELAS.items()},
           "exemplos": [{"pergunta": p, "sql": s} for p, s in EXEMPLOS],
           "limites": {"caracteres": SQL_MAX_CARACTERES, "linhas": SQL_MAX_LINHAS, "segundos": SQL_MAX_S,
                       "consultas_simultaneas": SQL_SIMULTANEAS},
           "download": {"sqlite": prefixo + "/dados/acervo-publico.sqlite", "sqlite_gz": prefixo + "/dados/acervo-publico.sqlite.gz",
                        "observacao": "o mesmo banco que /api/sql consulta; abra com sqlite3, DuckDB ou Datasette"}}
    if con is not None:
        m = meta(con)
        out["meta"] = m
        from . import prontos
        raiz = publico.pasta()
        try:
            extra = json.loads((raiz / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            extra = None
        if (not isinstance(extra, dict) or (raiz / "meta.json.tmp").exists()
                or any(extra.get(k) != m.get(k) for k in ("gerado_em", "execucao_id", "selo_execucao"))):
            out["download"]["aviso"] = "Metadados da publicação indisponíveis. Confira novamente em instantes."
            return out
        for campo, nome, sufixo in (("sqlite", publico.NOME_ARQUIVO, "sqlite"),
                                    ("sqlite_gz", publico.NOME_ARQUIVO + ".gz", "gz"),
                                    ("analises_sqlite", prontos.BANCO, "analises"),
                                    ("analises_zip", prontos.PACOTE, "zip")):
            tamanho = extra.get("bytes_" + sufixo)
            if not isinstance(tamanho, int) or tamanho <= 0:
                continue
            try:
                confere = (raiz / nome).stat().st_size == tamanho
            except OSError:
                confere = False
            if not confere:
                out["download"].pop(campo, None)
                out["download"]["aviso"] = "Há arquivos indisponíveis ou incompletos nesta publicação."
                continue
            out["download"][campo] = prefixo + "/dados/" + nome
            out["download"]["bytes_" + sufixo] = tamanho
            assinatura = extra.get("sha256_" + sufixo)
            if isinstance(assinatura, str) and re.fullmatch("[a-f0-9]{64}", assinatura):
                out["download"]["sha256_" + sufixo] = assinatura
    return out
