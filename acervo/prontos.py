"""Publicação atômica de consultas, páginas e pacotes para leitura sem recalcular."""
import csv
import io
import json
import sqlite3
import zipfile

from . import analises, resumos
from .fontes import sem_acento
from .painel import serie_anual
from .privacidade import mascarar_obj, mascarar_texto

BANCO = "analises.sqlite"
PACOTE = "analises.zip"
PAINEIS = ("painel", "compras", "temas", "servicos", "regiao")
ROTAS = (*PAINEIS, "ficha", "gastos", "pagamentos")


def compacto(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def abrir(pasta):
    p = pasta / BANCO
    if not p.is_file():
        return None
    con = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def preparar_paineis(src, con, servidor, meta):
    paineis, regioes, servicos = {}, {}, {}
    serie = serie_anual(src)
    for rota, func, render in (
            ("painel", servidor.painel, servidor.html_painel),
            ("temas", servidor.temas, servidor.html_temas),
            ("servicos", servidor.indicadores, servidor.html_servicos),
            ("regiao", servidor.comparacao, servidor.html_comparacao),
            ("compras", servidor.compras, servidor.html_compras)):
        def calcular(ano):
            if rota == "painel":
                return func(src, ano, serie=serie)
            if rota == "temas":
                return func(src, ano, painel_pronto=paineis.get(ano))
            return func(src, ano)
        padrao = calcular(None)
        if rota == "servicos":
            servicos = padrao
        anos = dict.fromkeys([padrao["ano"], *padrao["anos"]])
        for ano in anos:
            if not ano or not ano.isdigit() or len(ano) != 4:
                continue
            d = padrao if ano == padrao["ano"] else calcular(ano)
            if rota == "painel":
                paineis[ano] = d
            if rota == "regiao":
                regioes[ano] = d
            gravar_pagina(con, rota, ano, ano == padrao["ano"], d, render(d), meta)
    return paineis, servicos, regioes


def gravar_pagina(con, rota, chave, padrao, d, html, meta):
    dados = mascarar_obj(dict(d, publicacao=meta))
    con.execute("INSERT INTO pagina VALUES(?,?,?,?,?)",
                (rota, chave, int(padrao), compacto(dados), mascarar_texto(html)))


def preparar_recortes(pub, con, servidor, meta):
    from . import consultas
    anos = [r[0] for r in pub.execute("SELECT DISTINCT substr(mes,1,4) FROM pagamento_mensal ORDER BY 1")]
    for ano in anos:
        p = {"ano": ano}
        d = resumos.listar(pub, "pagamentos", p, 1, 40, referencia=meta.get("data_referencia"))
        d.update(gerado_em=meta["gerado_em"], execucao_id=meta["execucao_id"],
                 anos_detalhados=meta["anos_despesa_detalhada"])
        gravar_pagina(con, "pagamentos", ano, ano == anos[-1], d, servidor.html_resumo("pagamentos", d, p), meta)
    for ano in meta["anos_despesa_detalhada"]:
        padrao = ano == meta["anos_despesa_detalhada"][-1]
        for campo in (None, "funcao", "subfuncao"):
            codigos = [None] if not campo else [r[0] for r in pub.execute(
                f"SELECT DISTINCT {campo}_codigo FROM despesa_evento WHERE ano=? AND {campo}_codigo IS NOT NULL",
                (ano,))]
            for codigo in codigos:
                p = {"ano": str(ano)}
                if campo:
                    p[campo] = codigo
                d = consultas.gastos(pub, p)
                gravar_pagina(con, "gastos", compacto(p), padrao and not campo, d, "", meta)


def campo_csv(v):
    if isinstance(v, (dict, list)):
        return compacto(v)
    if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + v
    return v


def pacote(con, destino, manifesto, src):
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED, compresslevel=4) as z:
        z.writestr("catalogo.json", compacto(manifesto))
        # Permite sincronização a partir do último evento já importado, inclusive remoções.
        with z.open("eventos.csv", "w") as f, io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as txt:
            writer = csv.writer(txt, delimiter=";")
            writer.writerow(["evento_id", "execucao_id", "inicio", "fonte", "tipo", "registro_id"])
            writer.writerows(src.execute("""SELECT e.id,e.execucao_id,x.inicio,x.fonte,e.tipo,e.registro_id
                                           FROM eventos e JOIN execucoes x ON x.id=e.execucao_id ORDER BY e.id"""))
        for tipo in analises.CATALOGO:
            with z.open(tipo+".jsonl", "w") as f:
                for (linha,) in con.execute("SELECT dados FROM analise WHERE tipo=? ORDER BY id", (tipo,)):
                    f.write((linha+"\n").encode())
            with z.open(tipo+".csv", "w") as f, io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as txt:
                writer = csv.writer(txt, delimiter=";")
                colunas = None
                for (linha,) in con.execute("SELECT dados FROM analise WHERE tipo=? ORDER BY id", (tipo,)):
                    d = json.loads(linha)
                    if colunas is None:
                        colunas = list(d) if tipo != "verificacoes" else ["id", "titulo", "resumo", "regra", "evidencia_json"]
                        writer.writerow(colunas)
                    if tipo == "verificacoes":
                        d["evidencia_json"] = linha
                    writer.writerow([campo_csv(d.get(k)) for k in colunas])
        for rota in ROTAS:
            with z.open("paginas/"+rota+".jsonl", "w") as f:
                for (linha,) in con.execute("SELECT dados FROM pagina WHERE rota=? ORDER BY chave", (rota,)):
                    f.write((linha+"\n").encode())


def preparar(src, pub, caminho, hoje, meta):
    from . import servidor
    con = sqlite3.connect(caminho)
    pub.row_factory = sqlite3.Row
    publicacao = {k: meta[k] for k in ("execucao_id", "gerado_em", "selo_execucao", "anos_despesa_detalhada")}
    try:
        con.executescript("""
            CREATE TABLE pagina(rota TEXT, chave TEXT, padrao INTEGER, dados TEXT, html TEXT, PRIMARY KEY(rota,chave));
            CREATE TABLE analise(tipo TEXT, id TEXT, ano TEXT, titulo TEXT, resumo TEXT, busca TEXT,
                                 ordem INTEGER, dados TEXT, PRIMARY KEY(tipo,id));
            CREATE TABLE catalogo(dados TEXT);
        """)

        def salvar(tipo, id_, titulo, resumo, ano, ordem, **dados):
            doc = mascarar_obj(dict(id=id_, titulo=titulo, resumo=resumo, ano=ano, **dados))
            busca = sem_acento(" ".join([doc["id"], doc["titulo"], doc["resumo"], doc.get("cnpj") or "",
                                         doc.get("regra") or ""]))
            con.execute("INSERT INTO analise VALUES(?,?,?,?,?,?,?,?)",
                        (tipo, doc["id"], ano, doc["titulo"], doc["resumo"], busca, ordem, compacto(doc)))

        paineis, servicos, regioes = preparar_paineis(src, con, servidor, publicacao)
        preparar_recortes(pub, con, servidor, {**publicacao, "data_referencia": meta.get("data_referencia")})
        for (lid,) in pub.execute("SELECT licitacao_id FROM ficha"):
            d = resumos.detalhe(pub, lid)
            d.update(gerado_em=meta["gerado_em"], execucao_id=meta["execucao_id"],
                     anos_detalhados=meta["anos_despesa_detalhada"])
            gravar_pagina(con, "ficha", lid, False, d, servidor.html_resumo("ficha", d, {"id": lid}), publicacao)
        compras = (json.loads(r[0]) for r in con.execute("SELECT dados FROM pagina WHERE rota='compras'"))
        totais = analises.gerar(src, pub, hoje, salvar, paineis, servicos, regioes, compras)
        controle = dict(src.execute("""SELECT substr(r.data,1,7),sum(cast(round(r.valor*100) AS integer))
            FROM registros r JOIN versoes v USING(hash) WHERE r.fonte='tce_despesas' AND r.removido=0
            AND r.data IS NOT NULL AND r.valor IS NOT NULL AND json_extract(v.dados,'$.evento')='Valor Pago'
            GROUP BY 1"""))
        if dict(totais) != controle:
            raise ValueError("Pagamentos por data divergentes do acervo")
        con.execute("CREATE INDEX ix_tipo_ordem ON analise(tipo,ordem DESC,id)")
        contagem = dict(con.execute("SELECT tipo,count(*) FROM analise GROUP BY tipo"))
        paginas = dict.fromkeys(ROTAS, 0)
        paginas.update(con.execute("SELECT rota,count(*) FROM pagina GROUP BY rota"))
        manifesto = dict(publicacao, paginas=paginas, versao=1,
                         ultimo_evento=src.execute("SELECT max(id) FROM eventos").fetchone()[0],
                         incremental="eventos.csv no ZIP, ordenado por evento_id. Consulte /api/registros/{registro_id}.",
                         pacote="/dados/"+PACOTE, banco="/dados/"+BANCO,
                         consultas={k: dict(titulo=t, metodo=m, registros=contagem.get(k, 0),
                                            url="/api/pronto/"+k) for k, (t, m) in analises.CATALOGO.items()})
        con.execute("INSERT INTO catalogo VALUES(?)", (compacto(manifesto),))
        con.commit()
        if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Falha de integridade do banco de análises")
        pacote(con, caminho.with_suffix(".zip.tmp"), manifesto, src)
        return manifesto
    finally:
        con.close()


def consultar(con, tipo, p, pagina, limite):
    meta = json.loads(con.execute("SELECT dados FROM catalogo").fetchone()[0])
    if not tipo:
        return meta
    if tipo not in meta["consultas"]:
        return None
    base = dict(meta["consultas"][tipo], tipo=tipo, gerado_em=meta["gerado_em"], execucao_id=meta["execucao_id"],
                anos_despesa_detalhada=meta["anos_despesa_detalhada"])
    if p.get("id"):
        id_ = p["id"]
        if tipo == "fornecedores":
            id_ = analises.cnpj(id_) or id_
        r = con.execute("SELECT dados FROM analise WHERE tipo=? AND id=?", (tipo, id_)).fetchone()
        return dict(base, dados=json.loads(r[0])) if r else None
    where, args = "tipo=?", [tipo]
    if p.get("ano"):
        if not (p["ano"].isdigit() and len(p["ano"]) == 4):
            raise ValueError("Informe o ano com quatro algarismos")
        where += " AND ano=?"
        args.append(p["ano"])
    q = p.get("q", "").strip()
    if q:
        if len(q) > 200:
            raise ValueError("Busca limitada a 200 caracteres")
        where += " AND instr(busca,?)"
        args.append((analises.cnpj(q) if tipo in ("contratos", "fornecedores") else None) or sem_acento(q))
    total = con.execute("SELECT count(*) FROM analise WHERE "+where, args).fetchone()[0]
    campos = "dados" if p.get("completo") == "1" else "id,ano,titulo,resumo"
    rows = con.execute(f"SELECT {campos} FROM analise WHERE {where} ORDER BY ordem DESC,id LIMIT ? OFFSET ?",
                       [*args, limite, (pagina-1)*limite])
    return dict(base, total=total, pagina=pagina, limite=limite,
                resultados=[json.loads(r[0]) if campos == "dados" else dict(r) for r in rows])


def pagina_pronta(con, rota, p):
    if rota == "gastos" and p:
        if set(p) - {"ano", "funcao", "subfuncao"} or "ano" not in p:
            return None
        chave = compacto({k: p[k] for k in ("ano", "funcao", "subfuncao") if k in p})
    elif rota == "pagamentos" and set(p) - {"ano"}:
        return None
    elif rota == "ficha":
        if not p.get("id"):
            return None
        chave = p["id"]
    else:
        chave = p.get("ano")
    if chave:
        return con.execute("SELECT dados,html FROM pagina WHERE rota=? AND chave=?", (rota, chave)).fetchone()
    return con.execute("SELECT dados,html FROM pagina WHERE rota=? AND padrao=1", (rota,)).fetchone()
