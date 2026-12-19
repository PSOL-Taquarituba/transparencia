"""Resumos gerados junto com o SQLite público e consultas de leitura."""
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP

from .fontes import sem_acento
from .inventario import ITENS
from .privacidade import mascarar_texto
from .regiao import CIDADES

TABELAS = {
    "pagamento_mensal": ("TCE mensal, apenas Valor Pago, por órgão e fornecedor.", {
        "mes": "AAAA-MM", "orgao": "órgão pagador", "fornecedor": "nome publicado",
        "documento": "CNPJ ou CPF mascarado", "centavos": "valor em centavos", "eventos": "pagamentos",
        "ultima_data": "último pagamento", "id_registro": "exemplo de registro"}),
    "cobertura": ("Períodos observados em registros ativos. Lacuna não implica falha de coleta.", {
        "ibge": "código IBGE", "cidade": "município", "fonte": "coleção", "origem": "fonte de origem",
        "indicador": "indicador quando disponível", "unidade": "unidade publicada",
        "periodicidade": "granularidade da consulta", "primeira": "primeira competência",
        "ultima": "última competência", "periodos": "competências em JSON", "lacunas": "intervalos sem registro em JSON",
        "coleta": "última execução que viu um registro da série", "registros": "registros ativos",
        "sem_data": "registros sem competência", "id_registro": "exemplo de registro"}),
    "ficha": ("Pagamentos classificados pelo vínculo entre empenho e compra.", {
        "licitacao_id": "controle PNCP ou referência TCE", "alta": "pago com certeza alta",
        "media": "pago com certeza média", "pago": "total observado", "pagamentos": "eventos com valor",
        "primeiro": "primeiro pagamento", "ultimo": "último pagamento",
        "diferenca": "pago menos homologado", "diferenca_alta": "alta menos homologado",
        "status": "comparação com todos os vínculos", "status_alta": "somente alta certeza",
        "contratos": "contratos vinculados", "aditivos": "termos vinculados", "atas": "atas vinculadas"}),
}


def centavos(v):
    return int((Decimal(str(v)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def intervalo(inicio, fim):
    if len(inicio) == 4:
        return [str(a) for a in range(int(inicio), int(fim) + 1)]
    def indice(p):
        return int(p[:4]) * 12 + int(p[5:]) - 1
    return [f"{i // 12:04}-{i % 12 + 1:02}" for i in range(indice(inicio), indice(fim) + 1)]


def series(src):
    meses, cobertura = {}, {}
    controle = Counter()
    for rid, fonte, data, texto, coleta in src.execute("""
            SELECT r.id,r.fonte,r.data,v.dados,e.inicio FROM registros r JOIN versoes v USING(hash)
            LEFT JOIN execucoes e ON e.id=r.ultima_execucao WHERE r.removido=0 ORDER BY r.id"""):
        d = json.loads(texto)
        cod = str(d.get("municipio_ibge") or ("3521804" if fonte.startswith("itai_") else "3553807"))
        if fonte == "regiao" and cod not in CIDADES:
            continue
        origem = d.get("origem") if fonte == "regiao" else fonte
        mensal = origem in ("tce_despesas", "tce_receitas", "tce_despesas_detalhe", "sus_atendimentos",
                            "mds_protecao", "sus_cnes", "tce_resumo") or not d.get("indicador")
        chave = (cod, fonte, origem, d.get("indicador"), d.get("unidade"), "mensal" if mensal else "anual")
        if chave not in cobertura:
            cobertura[chave] = [set(), 0, 0, "", rid]
        c = cobertura[chave]
        c[1] += 1
        c[3] = max(c[3], coleta or "")
        mes = (data or "")[:7]
        if re.fullmatch("[12][0-9]{3}-(0[1-9]|1[0-2])", mes):
            c[0].add(mes if mensal else mes[:4])
        elif not mensal and re.fullmatch("[12][0-9]{3}", mes):
            c[0].add(mes)
        else:
            c[2] += 1
            continue
        if fonte != "tce_despesas" or d.get("evento") != "Valor Pago" or d.get("valor") is None:
            continue
        org, nome, doc = (mascarar_texto(d.get(k)) for k in ("orgao", "pessoa", "fornecedor_documento"))
        grupo = meses.setdefault((mes, org, nome, doc), [0, 0, "", rid])
        valor = centavos(d["valor"])
        grupo[0] += valor
        grupo[1] += 1
        grupo[2] = max(data, grupo[2])
        controle[mes, org] += valor
    linhas = []
    for (cod, fonte, origem, ind, un, freq), (datas, n, sem, coleta, rid) in cobertura.items():
        per = sorted(datas)
        faltas = [x for x in intervalo(per[0], per[-1]) if x not in datas] if per else []
        linhas.append(dict(ibge=cod, cidade=CIDADES.get(cod, cod), fonte=fonte, origem=origem,
                           indicador=ind, unidade=un, periodicidade=freq, primeira=min(datas, default=None),
                           ultima=max(datas, default=None), periodos=json.dumps(per), lacunas=json.dumps(faltas),
                           coleta=coleta or None, registros=n, sem_data=sem, id_registro=rid))
    # Só declarar ausência para indicadores previstos no inventário, nunca inferir valor zero.
    presentes = {(r["ibge"], r["origem"], r["indicador"]) for r in linhas}
    for cod, cidade in CIDADES.items():
        for fonte, indicadores, _ in ITENS:
            if not indicadores:
                continue
            for ind in indicadores if isinstance(indicadores, tuple) else (indicadores,):
                if (cod, fonte, ind) not in presentes:
                    linhas.append(dict(ibge=cod, cidade=cidade, fonte=fonte if cod == "3553807" else "regiao",
                                       origem=fonte, indicador=ind, periodos="[]", lacunas="[]", registros=0, sem_data=0))
                    presentes.add((cod, fonte, ind))
    pagamentos = [dict(mes=m, orgao=o, fornecedor=f, documento=d, centavos=v, eventos=n,
                       ultima_data=data, id_registro=rid) for (m, o, f, d), (v, n, data, rid) in meses.items()]
    return linhas, pagamentos, controle


def fichas(lics, desp, ligacoes, contratos, atas, termos, tolerancia):
    certeza = {(g["origem_id"], g["destino_id"]): g["certeza"] for g in ligacoes}
    por_compra = defaultdict(list)
    for e in desp:
        lid = e["licitacao_id"]
        if lid and e["evento"] == "Valor Pago" and e["valor"] is not None:
            chave = f"{e['ano']}|{e['orgao']}|{e['empenho']}"
            por_compra[lid].append((certeza[chave, lid], centavos(e["valor"]), e["data"]))
    contrato = {c["controle_pncp"]: c["licitacao_id"] for c in contratos if c["controle_pncp"]}
    nc = Counter(c["licitacao_id"] for c in contratos)
    na = Counter(a["licitacao_id"] for a in atas)
    nt = Counter(contrato.get(t["controle_contrato"]) for t in termos)
    for lid, lic in lics.items():
        eventos = por_compra[lid]
        datas = [d for _, _, d in eventos if d]
        soma = Counter()
        for nivel, valor, _ in eventos:
            soma[nivel] += valor
        alta, media = (soma[k] / 100 if k in soma else None for k in ("alta", "media"))
        pago = sum(soma.values()) / 100 if eventos else None
        hom = lic.get("valor_homologado")

        def comparar(v):
            if hom is None or v is None:
                return None, "sem_dado"
            return round(v - hom, 2), "acima" if v > hom * (1 + tolerancia) else "dentro"

        dif, status = comparar(pago)
        dif_a, status_a = comparar(alta)
        yield dict(licitacao_id=lid, alta=alta, media=media, pago=pago, pagamentos=len(eventos),
                   primeiro=min(datas, default=None), ultimo=max(datas, default=None),
                   diferenca=dif, diferenca_alta=dif_a, status=status, status_alta=status_a,
                   contratos=nc[lid], aditivos=nt[lid], atas=na[lid])


def linhas(con, sql, *args):
    return [dict(r) for r in con.execute(sql, args)]


def detalhe(con, lid):
    compra = con.execute("SELECT * FROM licitacao WHERE licitacao_id=?", (lid,)).fetchone()
    if compra is None:
        return None
    d = {"compra": dict(compra), "resumo": dict(con.execute(
        "SELECT * FROM ficha WHERE licitacao_id=?", (lid,)).fetchone()),
         "metodo": "Pagamentos do TCE detalhado nos anos disponíveis. Vínculos de certeza média exigem "
                   "conferência. Acima indica mais de 1% sobre o homologado. Confira aditivos e fornecedores. "
                   "Sem evento identificado não significa zero. Valores de contratos e aditivos não são somados."}
    for tabela, nome, ordem in (("item", "itens", "numero_item"), ("contrato", "contratos", "data_assinatura"),
                                ("ata", "atas", "vigencia_inicio"), ("empenho", "empenhos", "primeira_data")):
        d[nome] = linhas(con, f"SELECT * FROM {tabela} WHERE licitacao_id=? ORDER BY {ordem}", lid)
    d["aditivos"] = linhas(con, """SELECT * FROM aditivo WHERE controle_contrato IN
        (SELECT controle_pncp FROM contrato WHERE licitacao_id=?) ORDER BY data""", lid)
    d["vinculos"] = linhas(con, """SELECT * FROM ligacao WHERE (destino_tipo='licitacao' AND destino_id=?)
        OR (origem_tipo='licitacao' AND origem_id=?)""", lid, lid)
    d["documentos"] = linhas(con, """SELECT * FROM documento WHERE id_registro IN
        (SELECT CAST(origem_id AS INTEGER) FROM ligacao WHERE destino_tipo='licitacao'
         AND destino_id=? AND origem_tipo='documento') ORDER BY data""", lid)
    d["pagamentos"] = linhas(con, """SELECT data,ano,orgao,empenho,fornecedor,fornecedor_documento,valor,id_registro
        FROM despesa_evento WHERE licitacao_id=? AND evento='Valor Pago' ORDER BY data,id_registro""", lid)
    vinc = {g["origem_id"]: g for g in d["vinculos"] if g["origem_tipo"] == "empenho"}
    for r in d["empenhos"] + d["pagamentos"]:
        g = vinc.get(f"{r['ano']}|{r['orgao']}|{r['empenho']}", {})
        r.update(certeza=g.get("certeza"), metodo=g.get("metodo"))
    refs = {("licitacao", lid)} | {("empenho", k) for k in vinc}
    refs.update((tipo, r["controle_pncp"]) for tipo in ("contrato", "ata") for r in d[tipo + "s"])
    d["alertas"] = [dict(r) for r in con.execute("SELECT * FROM alerta")
                    if (r["referencia_tipo"], r["referencia_id"]) in refs]
    return d


def formatos_cnpj(texto):
    digitos = re.sub(r"[./\s-]", "", texto or "")
    if re.fullmatch("[0-9]{14}", digitos):
        return digitos, f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"


def listar(con, rota, p, pagina, limite, *, referencia=None):
    args, filtros = [], []
    resultado = {}
    q = p.get("q", "").strip()
    if len(q) > 200:
        raise ValueError("Busca limitada a 200 caracteres")
    if q:
        con.create_function("normal", 1, lambda x: sem_acento(str(x or "")), deterministic=True)
    ano = p.get("ano", "")
    if ano and not re.fullmatch("[12][0-9]{3}", ano):
        raise ValueError("Use ano com quatro dígitos")
    if rota == "fichas":
        sql = """SELECT f.*, l.ano,l.chave,l.objeto,l.origem,l.valor_homologado,l.situacao
                 FROM ficha f JOIN licitacao l USING(licitacao_id)"""
        ordem = "l.ano DESC,l.abertura_propostas DESC,f.licitacao_id"
        if ano:
            filtros.append("l.ano=?")
            args.append(int(ano))
        if q:
            filtros.append("""(instr(normal(l.objeto),normal(?)) OR instr(normal(l.licitacao_id),normal(?))
                OR instr(normal(l.chave),normal(?)) OR l.licitacao_id IN
                (SELECT licitacao_id FROM contrato WHERE instr(normal(fornecedor),normal(?))
                 UNION SELECT licitacao_id FROM empenho WHERE instr(normal(fornecedor),normal(?))))""")
            args.extend([q] * 5)
        if p.get("status"):
            filtros.append("f.status=?")
            args.append(p["status"])
        resultado["metodo"] = "Ano da compra. O pago reúne os anos detalhados disponíveis, inclusive vínculos médios."
    elif rota == "cobertura":
        sql = "SELECT * FROM cobertura"
        ordem = "cidade,fonte,origem,indicador,unidade"
        if p.get("ausentes") == "1":
            filtros.append("registros=0")
        for campo in ("ibge", "fonte", "indicador", "origem"):
            if p.get(campo):
                filtros.append(campo + "=?")
                args.append(p[campo])
        if q:
            filtros.append("instr(normal(cidade||' '||fonte||' '||origem||' '||coalesce(indicador,'')),normal(?))")
            args.append(q)
        resultado["metodo"] = ("Períodos com registros ativos. Lacunas internas podem refletir periodicidade "
                               "irregular ou ausência de publicações. A causa não é conhecida e o valor não é zero.")
    else:
        sql = "SELECT *, centavos/100.0 AS pago FROM pagamento_mensal"
        ordem = "mes DESC,centavos DESC,id_registro"
        ano = int(ano or con.execute("SELECT substr(max(mes),1,4) FROM pagamento_mensal").fetchone()[0] or 0)
        if p.get("orgao"):
            filtros.append("orgao=?")
            args.append(p["orgao"])
        cnpj = formatos_cnpj(q)
        if cnpj:
            filtros.append("documento IN (?,?)")
            args.extend(cnpj)
        elif q:
            filtros.append("(instr(normal(fornecedor),normal(?)) OR instr(documento,?))")
            args.extend([q, q])
        where = " AND ".join(filtros + ["mes BETWEEN ? AND ?"])
        serie = linhas(con, f"""SELECT mes,sum(centavos) AS centavos,max(ultima_data) AS ultima_data
            FROM pagamento_mensal WHERE {where} GROUP BY mes ORDER BY mes""", *args, f"{ano-1}-01", f"{ano}-12")
        atual = {r["mes"][5:]: r["centavos"] for r in serie if r["mes"][:4] == str(ano)}
        anterior = {r["mes"][5:]: r["centavos"] for r in serie if r["mes"][:4] == str(ano-1)}
        comuns = sorted(atual.keys() & anterior.keys())
        # O mês é o da data do pagamento. Uma competência posterior pode trazer estornos.
        observados = {f"{ano}-{m}" for m in atual}
        disponiveis = observados
        if filtros:
            disponiveis = {r[0] for r in con.execute(
                "SELECT DISTINCT mes FROM pagamento_mensal WHERE mes BETWEEN ? AND ?",
                (f"{ano}-01", f"{ano}-12"))}
        calendario = {f"{ano}-{m:02d}" for m in range(1, 13)
                      if ano and referencia and f"{ano}-{m:02d}" <= referencia[:7]}
        resultado["cobertura_mensal"] = {
            "data_referencia": referencia,
            "meses_com_registros": sorted(observados),
            "meses_sem_registros_no_acervo": sorted(calendario - disponiveis),
            "meses_sem_resultado_para_filtros": sorted((calendario & disponiveis) - observados),
        }
        a = sum(atual[m] for m in comuns) if comuns else None
        b = sum(anterior[m] for m in comuns) if comuns else None
        resultado.update(ano=ano, serie=serie, meses_comuns=comuns,
                         pago=sum(atual.values()) / 100 if atual else None,
                         comparavel=a / 100 if comuns else None, anterior=b / 100 if comuns else None,
                         variacao_pct=round(100 * (a-b) / b, 2) if b else None,
                         metodo="TCE mensal, somente Valor Pago. Comparação nominal nos meses com pagamento "
                                "observado nos dois anos para o filtro. O mês mais recente pode estar incompleto.")
        # A fonte anual classifica os pagamentos sem ser somada à fonte mensal.
        area = ["ano=?", "evento='Valor Pago'"]
        valores = [ano]
        if p.get("orgao"):
            area.append("orgao=?")
            valores.append(p["orgao"])
        if cnpj:
            area.append("fornecedor_documento IN (?,?)")
            valores.extend(cnpj)
        elif q:
            area.append("(instr(normal(fornecedor),normal(?)) OR instr(fornecedor_documento,?))")
            valores.extend([q, q])
        resultado["areas_arquivo_anual"] = linhas(con, f"""
            SELECT funcao_codigo,funcao,round(sum(valor),2) AS pago FROM despesa_evento
            WHERE {' AND '.join(area)} GROUP BY funcao_codigo,funcao ORDER BY pago DESC""", *valores)
        filtros.append("mes BETWEEN ? AND ?")
        args.extend([f"{ano}-01", f"{ano}-12"])
    if filtros:
        sql += " WHERE " + " AND ".join(filtros)
    total = con.execute(f"SELECT count(*) FROM ({sql})", args).fetchone()[0]
    regs = linhas(con, sql + f" ORDER BY {ordem} LIMIT ? OFFSET ?", *args, limite, (pagina-1)*limite)
    if rota == "cobertura":
        for r in regs:
            r["observacao"] = ("Sem registros ativos no acervo para o indicador previsto" if not r["registros"]
                               else "Sem competência identificada" if not r["primeira"] else None)
            for k in ("periodos", "lacunas"):
                r[k] = json.loads(r[k])
    return dict(resultado, total=total, pagina=pagina, limite=limite, registros=regs)
