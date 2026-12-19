"""Indicadores derivados da versão ativa do acervo, sem chamadas externas."""
import datetime
import re
from collections import Counter, defaultdict


def repasses(con, ano):
    """A classificação 1.7.1 identifica repasses correntes da União desde 2022."""
    if ano < "2022":
        return None
    grupos = {"171": "total", "171151": "fpm", "1713": "sus", "1714": "fnde"}
    meses = defaultdict(dict)
    totais = {}
    for mes, codigo, entradas, negativos, faltas in con.execute("""
        SELECT escopo, substr(json_extract(dados,'$.alinea'),1,8) AS codigo,
               sum(max(0,cast(round(valor*100) AS integer))),
               sum(min(0,cast(round(valor*100) AS integer))), count(*)-count(valor)
        FROM registros JOIN versoes USING(hash)
        WHERE fonte='tce_receitas' AND removido=0 AND escopo BETWEEN ? AND ?
          AND json_extract(dados,'$.alinea') GLOB '171[0-9][0-9][0-9][0-9][0-9]*'
        GROUP BY escopo, codigo""", (ano+"-01", ano+"-12")):
        if faltas:
            return None
        for prefixo, nome in grupos.items():
            if codigo.startswith(prefixo):
                for destino in (meses[mes], totais):
                    item = destino.setdefault(nome, [0, 0])
                    item[0] += entradas
                    item[1] += negativos
    if not totais:
        return None
    def converter(d):
        return {k: {"entradas": e/100, "negativos": n/100, "liquido": (e+n)/100}
                for k, (e, n) in d.items()}
    return {"meses": {m: converter(v) for m, v in meses.items()}, "totais": converter(totais),
            "metodo": "TCE, alíneas 171. FPM, SUS e FNDE são partes do total. Negativos podem "
                      "incluir deduções ou estornos. Apenas meses com registros."}


def serie_anual(con):
    """Receita e pagamentos por ano, só de anos com os 12 meses válidos nas duas séries.
    Ano incompleto fica fora para não parecer queda. Devolve (anos completos, anos incompletos)."""
    meses = defaultdict(dict)
    for mes, fonte, centavos in con.execute("""
        SELECT escopo, fonte,
               CASE WHEN count(*)=count(valor) THEN sum(cast(round(valor*100) AS integer)) END
        FROM registros r JOIN versoes v USING(hash)
        WHERE removido=0 AND escopo GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'
          AND (fonte='tce_receitas' OR
              (fonte='tce_despesas' AND json_extract(dados,'$.evento')='Valor Pago'))
        GROUP BY escopo, fonte"""):
        meses[mes]["receita" if fonte == "tce_receitas" else "pago"] = centavos
    anos = defaultdict(list)
    for mes, v in meses.items():
        if not "01" <= mes[5:] <= "12":
            continue
        validos = anos[mes[:4]]
        if v.get("receita") is not None and v.get("pago") is not None:
            validos.append(v)
    completos = [{"ano": a, "receita": sum(v["receita"] for v in vs) / 100,
                  "pago": sum(v["pago"] for v in vs) / 100}
                 for a, vs in sorted(anos.items()) if len(vs) == 12]
    incompletos = {a: len(vs) for a, vs in sorted(anos.items()) if len(vs) != 12}
    return completos, incompletos


def painel(con, ano=None, *, serie=None):
    if ano is not None and not re.fullmatch(r"[1-9][0-9]{3}", ano):
        raise ValueError("Informe o ano com quatro algarismos")
    anos = [r[0] for r in con.execute("""
        SELECT DISTINCT substr(data,1,4) AS ano FROM registros
        WHERE removido=0 AND data IS NOT NULL
        AND fonte IN ('ibge_cidade','tce_receitas','tce_despesas') ORDER BY ano DESC""")]
    ano = ano or (anos[0] if anos else str(datetime.date.today().year))
    cidade = {}
    for indicador, medida, rid in con.execute("""
        SELECT escopo, json_extract(dados,'$.medida'), r.id
        FROM registros r JOIN versoes v USING(hash)
        WHERE fonte='ibge_cidade' AND removido=0 AND data=?""", (ano + "-01-01",)):
        cidade[indicador] = {"medida": medida, "registro": rid}
    pop = cidade.get("censo") or cidade.get("estimativa")
    populacao = pop["medida"] if pop else None

    ipca_row = con.execute("""
        SELECT json_extract(dados,'$.medida'), r.id FROM registros r JOIN versoes v USING(hash)
        WHERE fonte='ibge_ipca' AND removido=0 AND data=?
          AND json_extract(dados,'$.indicador')='ipca_media_anual'
    """, (ano + "-01-01",)).fetchone()
    ipca_base = con.execute("""
        SELECT substr(data,1,4), json_extract(dados,'$.medida') FROM registros r JOIN versoes v USING(hash)
        WHERE fonte='ibge_ipca' AND removido=0 AND json_extract(dados,'$.indicador')='ipca_media_anual'
        ORDER BY data DESC LIMIT 1
    """).fetchone()
    pib_real = None
    if cidade.get("pib") and ipca_row and ipca_base and ipca_row[0]:
        pib_real = {"valor": round(cidade["pib"]["medida"] * (ipca_base[1] / ipca_row[0]), 2),
                    "base_ano": ipca_base[0]}

    # Soma em centavos. Uma linha sem valor invalida o total daquela série no mês.
    anterior_ano = str(int(ano) - 1)
    valores = defaultdict(dict)
    orgaos = defaultdict(Counter)
    for mes, fonte, orgao, centavos in con.execute("""
        SELECT escopo, fonte, orgao,
               CASE WHEN count(*)=count(valor) THEN sum(cast(round(valor*100) AS integer)) END
        FROM registros r JOIN versoes v USING(hash)
        WHERE removido=0 AND escopo BETWEEN ? AND ?
          AND (fonte='tce_receitas' OR
              (fonte='tce_despesas' AND json_extract(dados,'$.evento')='Valor Pago'))
        GROUP BY escopo, fonte, orgao""", (anterior_ano + "-01", ano + "-12")):
        chave = "receita" if fonte == "tce_receitas" else "pago"
        anterior = valores[mes].get(chave, 0)
        valores[mes][chave] = (anterior + centavos if anterior is not None
                               and centavos is not None else None)
        if chave == "pago" and centavos is not None:
            orgaos[mes][orgao or "Sem órgão"] += centavos

    meses, comuns, por_orgao = [], [], Counter()
    receita = pago = 0
    for i in range(1, 13):
        mes = f"{ano}-{i:02d}"
        r, p = valores[mes].get("receita"), valores[mes].get("pago")
        situacao = {k: ("sem_registros" if k not in valores[mes] else
                        "valor_ausente" if valores[mes][k] is None else "disponivel")
                    for k in ("receita", "pago")}
        meses.append({"mes": mes, "receita": None if r is None else r / 100,
                      "pago": None if p is None else p / 100, "situacao": situacao})
        if r is not None and p is not None:
            comuns.append(mes)
            receita += r
            pago += p
            por_orgao.update(orgaos[mes])
    totais = None
    if comuns:
        totais = {"receita": receita / 100, "pago": pago / 100,
                  "pago_por_habitante": round(pago / 100 / populacao, 2) if populacao else None,
                  "pago_por_orgao": {k: v / 100 for k, v in por_orgao.most_common()}}
    pares = [m for m in comuns if all(valores[anterior_ano + m[4:]].get(k) is not None
                                      for k in ("receita", "pago"))]
    comparacao = None
    if pares:
        comparacao = {"meses": [m[5:] for m in pares]}
        for k in ("receita", "pago"):
            antes = sum(valores[anterior_ano + m[4:]][k] for m in pares)
            atual = sum(valores[m][k] for m in pares)
            comparacao[k] = {"anterior": antes / 100, "atual": atual / 100,
                             "variacao_pct": round(100 * (atual - antes) / antes, 2) if antes > 0 else None}
    completos, incompletos = serie if serie is not None else serie_anual(con)
    return {"serie_anual": completos, "serie_anual_anos_incompletos": incompletos,
            "repasses_correntes": repasses(con, ano), "comparacao_nominal": comparacao, "ano": ano, "anos": anos, "municipio_ibge": "3553807", "moeda": "BRL",
            "ibge": cidade, "populacao": populacao, "ipca": ipca_row[0] if ipca_row else None, "pib_real": pib_real,
            "meses": meses,
            "meses_comuns": comuns, "totais": totais,
            "metodo": "Totais por competência do TCE, apenas nos meses com valores nas duas séries. "
                      "Uma linha sem valor impede somar a série naquele mês. Receitas após deduções e apenas Valor Pago "
                      "do TCE, incluindo previdência e Câmara. Pode haver transferências internas. "
                      "A presença de registros não garante fechamento contábil. "
                      "População do mesmo ano, com preferência pelo Censo. PIB nominal em reais."}
