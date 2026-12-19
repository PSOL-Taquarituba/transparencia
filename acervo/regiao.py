"""Comparações regionais no mesmo ano e com denominadores explícitos."""
import json
import re
from collections import defaultdict

from .fontes import VIZINHOS
from .indicadores import razao

CIDADES = {"3553807": "Taquarituba", **VIZINHOS}
# As chaves regionais começam pelo código IBGE de sete dígitos.
FILTRO_REGIAO = "(r.fonte != 'regiao' OR substr(r.chave,1,7) IN (" + ",".join("?" for _ in VIZINHOS) + "))"
# Origens regionais guardadas para consulta em /api/registros, fora dos cálculos desta comparação.
FORA_DA_COMPARACAO = {"tce_iegm", "sinisa_drenagem", "fnde_pnate", "mds_protecao", "ibge_demografia",
                      "tce_obras", "transferegov", "tse_eleicoes", "pncp_contratos", "pncp_licitacoes"}
METRICAS = {
    "habitantes": ("População", "pessoas"),
    "pib_hab": ("PIB por habitante", "R$"),
    "lavouras_hab": ("Valor da produção das lavouras por habitante · IBGE/PAM", "R$"),
    "ocupados_mil": ("Pessoal ocupado nas organizações locais por mil habitantes · IBGE/CEMPRE", "pessoas"),
    "infantil": ("Creche e pré-escola municipais", "matrículas"),
    "infantil_por_matricula": ("Educação infantil por matrícula", "R$"),
    "iniciais": ("1º ao 5º ano na rede municipal", "matrículas"),
    "ideb": ("Ideb municipal dos anos iniciais", "pontos"),
    "ideb_finais": ("Ideb público dos anos finais", "pontos"),
    "ideb_medio": ("Ideb público do ensino médio", "pontos"),
    "pnae_total": ("Repasses FNDE · PNAE alimentação escolar", "R$"),
    "educacao_hab": ("Educação por habitante", "R$"),
    "saude_hab": ("Saúde por habitante", "R$"),
    "consultas": ("Consultas médicas em atenção primária", "procedimentos"),
    "consultas_mil": ("Consultas primárias por mil habitantes", "procedimentos"),
    "cnes_sus": ("Estabelecimentos com atendimento SUS (CNES)", "unidades"),
    "cnes_ubs": ("Unidades Básicas de Saúde (UBS no CNES)", "unidades"),
    "pessoal_hab": ("Pessoal e encargos por habitante", "R$"),
    "dtp_pct_rcl": ("Despesa com pessoal LRF / RCL ajustada", "%"),
    "dcl_pct_rcl": ("Dívida consolidada líquida / RCL ajustada", "%"),
    "tributos_pct": ("Receita tributária própria / receita corrente", "%"),
    "transferencias_pct": ("Transferências correntes / receita corrente", "%"),
    "investimentos_hab": ("Investimentos pagos por habitante", "R$"),
    "uniao_corrente_hab": ("Repasses correntes brutos da União por habitante", "R$"),
    "emendas_hab": ("Emendas parlamentares federais pagas por habitante", "R$"),
    "agua_censo_pct": ("Domicílios com rede geral de água principal (Censo)", "%"),
    "lixo_censo_pct": ("Domicílios com coleta de lixo (Censo)", "%"),
    "esgoto_censo_pct": ("Moradores com rede de esgoto ou fossa ligada (Censo)", "%"),
    "IAG0001": ("População total com rede de água (SINISA)", "%"),
    "IAG2013": ("Perdas totais de água na distribuição (SINISA)", "%"),
    "IRS0001": ("População total com coleta de resíduos (SINISA)", "%"),
    "IRS0005": ("População total com coleta seletiva (SINISA)", "%"),
    "IRS3002": ("Disposição final inadequada de resíduos (SINISA)", "%"),
    "IFR2002": ("Despesa de manejo de resíduos por habitante (SINISA)", "R$/hab.ano"),
    "IES0001": ("População com rede de esgoto (SINISA)", "%"),
    "IES2004": ("Tratamento do esgoto coletado (SINISA)", "%"),
    "IFE2005": ("Exploração do esgoto por economia ativa (SINISA)", "R$/ano"),
}


def _pct(valor, base):
    return round(100 * valor / base, 2) if valor is not None and base else None


def selecionar_referencias(perfis, ano, censo):
    """Distâncias descritivas entre municípios. Cada dimensão vale um terço."""
    def relativa(a, b):
        return abs(a - b) / max(a, b) if a or b else 0

    base = perfis["3553807"]
    linhas = []
    for cod in VIZINHOS:
        viz = perfis[cod]
        porte = relativa(base["habitantes"], viz["habitantes"])
        infra = sum(abs(base[k] - viz[k]) for k in ("agua", "esgoto", "lixo")) / 300
        economia = sum(relativa(base[k], viz[k]) for k in ("lavouras_hab", "ocupados_mil")) / 2
        linhas.append(dict(municipio_ibge=cod, nome=CIDADES[cod], porte=porte,
                           infraestrutura=infra, economia=economia, distancia=(porte + infra + economia) / 3))
    linhas.sort(key=lambda x: (x["distancia"], x["municipio_ibge"]))
    return {"ano": ano, "censo": censo, "perfis": perfis, "distancias": linhas,
            "selecionadas": [x["municipio_ibge"] for x in linhas[:2]]}


def referencias(con):
    """Base comum mais recente, fixa ao navegar pelos anos do painel."""
    series = defaultdict(lambda: defaultdict(dict))
    for fonte, data, texto in con.execute("""
        SELECT r.fonte,r.data,v.dados FROM registros r JOIN versoes v USING(hash)
        WHERE r.removido=0 AND (r.fonte IN ('ibge_cidade','ibge_economia','ibge_domicilios','ibge_esgoto')
        OR (r.fonte='regiao' AND json_extract(v.dados,'$.origem') IN
            ('ibge_cidade','ibge_economia','ibge_domicilios','ibge_esgoto')))
        ORDER BY r.id"""):
        d = json.loads(texto)
        cod = d.get("municipio_ibge") if fonte == "regiao" else "3553807"
        k, valor = d.get("indicador"), d.get("medida")
        if cod not in CIDADES or not data or not isinstance(valor, (float, int)) or valor < 0:
            continue
        unidade = {"pam_v215_0": "Mil Reais", "cempre_2022_v707": "Pessoas"}.get(k)
        if unidade and d.get("unidade") != unidade:
            continue
        series[data[:4]][cod][k] = valor

    def completo(ano, chaves):
        return all(all(k in series[ano].get(c, {}) for k in chaves) for c in CIDADES)

    anos = sorted(series, reverse=True)
    censo = next((a for a in anos if completo(a, ("agua_72144", "agua_72129", "46290", "46292",
                                                 "lixo_2520", "lixo_10972")) and
                  all(0 <= series[a][c][num] <= series[a][c][den] and series[a][c][den] > 0
                      for c in CIDADES for num, den in (("agua_72144", "agua_72129"),
                          ("46290", "46292"), ("lixo_2520", "lixo_10972")))), None)
    ano = next((a for a in anos if completo(a, ("pam_v215_0", "cempre_2022_v707")) and
                all(series[a][c].get("censo") or series[a][c].get("estimativa") for c in CIDADES)), None)
    if not ano or not censo:
        return None
    perfis = {}
    for cod in CIDADES:
        v, i = series[ano][cod], series[censo][cod]
        pop = v.get("censo") or v["estimativa"]
        perfis[cod] = dict(nome=CIDADES[cod], habitantes=pop, agua=_pct(i["agua_72144"], i["agua_72129"]),
                           esgoto=_pct(i["46290"], i["46292"]), lixo=_pct(i["lixo_2520"], i["lixo_10972"]),
                           lavouras_hab=razao(v["pam_v215_0"] * 1000, pop),
                           ocupados_mil=razao(v["cempre_2022_v707"] * 1000, pop))
    return selecionar_referencias(perfis, ano, censo)


def comparacao(con, ano=None):
    if ano is not None and not re.fullmatch("[1-9][0-9]{3}", ano):
        raise ValueError("Informe um ano de quatro dígitos")
    anos = [r[0] for r in con.execute(f"""
        SELECT DISTINCT substr(data,1,4) AS ano FROM registros r WHERE removido=0 AND {FILTRO_REGIAO}
        AND fonte IN ('tesouro_dca','tesouro_fiscal','sus_atendimentos','sinisa_esgoto',
                      'sinisa_agua','sinisa_residuos','inep_escola','fnde_pnae','regiao')
        ORDER BY ano DESC""", tuple(VIZINHOS))]
    ultimo = con.execute("SELECT max(escopo) FROM registros WHERE fonte='tesouro_dca' AND removido=0").fetchone()[0]
    ano = ano or ultimo or (anos[0] if anos else None)
    valores = defaultdict(dict)
    ids = defaultdict(dict)
    consultas = defaultdict(dict)
    tce_mensal = defaultdict(lambda: defaultdict(dict))
    for rid, fonte, texto in con.execute(f"""
        SELECT r.id,r.fonte,v.dados FROM registros r JOIN versoes v USING(hash)
        WHERE r.removido=0 AND {FILTRO_REGIAO} AND r.data BETWEEN ? AND ?
          AND r.fonte IN ('tesouro_dca','tesouro_fiscal','ibge_cidade','inep_escola','fnde_pnae',
                          'sus_atendimentos','sinisa_esgoto','sinisa_agua','sinisa_residuos','regiao','ibge_economia')
        ORDER BY r.data, r.id""", (*VIZINHOS, f"{ano}-01-01", f"{ano}-12-31")):
        d = json.loads(texto)
        cod = d.get("municipio_ibge", "3553807")
        indicador = d.get("indicador")
        if fonte == "ibge_economia" or d.get("origem") == "ibge_economia":
            unidade = {"pam_v215_0": "Mil Reais", "cempre_2022_v707": "Pessoas"}.get(indicador)
            if not unidade or d.get("unidade") != unidade:
                continue
        if not indicador or d.get("origem") in FORA_DA_COMPARACAO:
            continue
        if indicador == "0301010064":
            consultas[cod][d["competencia"]] = d["medida"]
            indicador = indicador + "-" + d["competencia"]
        elif indicador in ("tce_receita_liquida", "tce_pago") and "competencia" in d:
            tce_mensal[cod][d["competencia"]][indicador] = d["medida"]
            continue
        elif "competencia" in d:
            continue
        valores[cod][indicador] = d["medida"]
        ids[cod][indicador] = rid

    em_taq = 0.0
    em_taq_n = 0
    for rid, texto in con.execute("""
        SELECT r.id, v.dados FROM registros r JOIN versoes v USING(hash)
        WHERE r.removido=0 AND r.fonte='cgu_emendas' AND r.data BETWEEN ? AND ?
    """, (f"{ano}-01-01", f"{ano}-12-31")):
        d = json.loads(texto)
        if isinstance(d.get("valor"), (int, float)):
            em_taq += d["valor"]
            em_taq_n += 1
    if em_taq_n:
        valores["3553807"]["emendas_pagas"] = round(em_taq, 2)

    for fonte, data, texto in con.execute("""
        SELECT r.fonte, substr(r.data,1,7), v.dados FROM registros r JOIN versoes v USING(hash)
        WHERE r.removido=0 AND r.fonte IN ('tce_receitas','tce_despesas') AND r.data BETWEEN ? AND ?
    """, (f"{ano}-01-01", f"{ano}-12-31")):
        d = json.loads(texto)
        v = d.get("valor")
        if v is None:
            continue
        comp = d.get("competencia") or data
        if fonte == "tce_receitas":
            tce_mensal["3553807"][comp]["tce_receita_liquida"] = round(
                tce_mensal["3553807"][comp].get("tce_receita_liquida", 0.0) + v, 2)
        elif d.get("evento") == "Valor Pago":
            tce_mensal["3553807"][comp]["tce_pago"] = round(
                tce_mensal["3553807"][comp].get("tce_pago", 0.0) + v, 2)

    # Séries estruturais (último Censo de esgoto/água/lixo e último CNES disponível por cidade)
    notas_cobertura = {}
    for rid, fonte, texto in con.execute(f"""
        SELECT r.id, r.fonte, v.dados FROM registros r JOIN versoes v USING(hash)
        WHERE r.removido=0 AND {FILTRO_REGIAO}
          AND (r.fonte IN ('ibge_esgoto', 'ibge_domicilios', 'sus_cnes')
               OR (r.fonte='regiao' AND json_extract(v.dados, '$.origem') IN ('ibge_esgoto', 'ibge_domicilios', 'sus_cnes')))
        ORDER BY r.data ASC, r.id ASC""", tuple(VIZINHOS)):
        d = json.loads(texto)
        cod = d.get("municipio_ibge", "3553807")
        ind = d.get("indicador")
        if ind in ("46290", "46292", "agua_72129", "agua_72144", "lixo_10972", "lixo_2520",
                   "cnes_total", "cnes_sus", "cnes_ubs", "cnes_hospital", "cnes_caps", "cnes_pronto_atendimento"):
            valores[cod][ind] = d["medida"]
            ids[cod][ind] = rid
            notas_cobertura[d.get("origem") or fonte] = str(d.get("ano") or "")

    # O período de Taquarituba é fixo para a linha inteira. Uma lacuna em
    # um vizinho retira apenas aquela célula, sem encurtar a série dos demais.
    meses = sorted(consultas["3553807"])
    cidades = []
    for cod, nome in CIDADES.items():
        v = valores[cod]
        pop = v.get("censo") or v.get("estimativa")
        def soma(chaves):
            if all(k in v for k in chaves):
                return sum(v[k] for k in chaves)
        infantil = soma(("creche", "pre"))
        n = sum(consultas[cod][m] for m in meses) if meses and set(meses) <= consultas[cod].keys() else None
        meses_tce = sorted(m for m, val in tce_mensal[cod].items()
                           if "tce_receita_liquida" in val and "tce_pago" in val)
        dados = {
            "habitantes": pop,
            "pib_hab": razao(v.get("pib"), pop),
            "lavouras_hab": razao(v["pam_v215_0"] * 1000, pop) if v.get("pam_v215_0") is not None else None,
            "ocupados_mil": razao(v["cempre_2022_v707"] * 1000, pop) if v.get("cempre_2022_v707") is not None else None,
            "infantil": infantil,
            "infantil_por_matricula": razao(v.get("educacao_365"), infantil),
            "iniciais": soma([f"ano{i}" for i in range(1, 6)]),
            "ideb": v.get("ideb"),
            "ideb_finais": v.get("ideb_finais"),
            "ideb_medio": v.get("ideb_medio"),
            "pnae_total": v.get("pnae_total"),
            "consultas": n,
            "consultas_mil": razao(n * 1000, pop) if n is not None else None,
            "cnes_sus": v.get("cnes_sus"),
            "cnes_ubs": v.get("cnes_ubs"),
            "dtp_pct_rcl": v.get("dtp_pct_rcl"),
            "dcl_pct_rcl": v.get("dcl_pct_rcl"),
            "tributos_pct": _pct(v.get("tributos_proprios"), v.get("receita_corrente")),
            "transferencias_pct": _pct(v.get("transferencias_correntes"), v.get("receita_corrente")),
            "investimentos_hab": razao(v.get("investimentos"), pop),
            "emendas_hab": razao(v.get("emendas_pagas"), pop),
            "agua_censo_pct": _pct(v.get("agua_72144"), v.get("agua_72129")),
            "lixo_censo_pct": _pct(v.get("lixo_2520"), v.get("lixo_10972")),
            "esgoto_censo_pct": _pct(v.get("46290"), v.get("46292")),
        }
        for k in ("saude", "educacao", "pessoal", "uniao_corrente"):
            dados[k+"_hab"] = razao(v.get(k), pop)
        for k in ("IAG0001", "IAG2013", "IRS0001", "IRS0005", "IRS3002", "IFR2002", "IES0001", "IES2004", "IFE2005"):
            dados[k] = v.get(k)
        tce_resumo = {
            "meses": len(meses_tce),
            "receita_liquida": round(sum(tce_mensal[cod][m]["tce_receita_liquida"] for m in meses_tce), 2) if meses_tce else None,
            "pago": round(sum(tce_mensal[cod][m]["tce_pago"] for m in meses_tce), 2) if meses_tce else None,
        }
        cidades.append({"municipio_ibge": cod, "nome": nome, "indicadores": dados,
                        "registros": ids[cod], "valores_origem": v,
                        "tce_mensal_resumo": tce_resumo,
                        "meses_disponiveis": sorted(consultas[cod])})
    return {"ano": ano, "anos": anos, "municipios": cidades, "meses_sus_referencia": meses,
            "referencias": referencias(con),
            "notas_cobertura": notas_cobertura,
            "metricas": {k: {"nome": n, "unidade": u} for k, (n, u) in METRICAS.items()},
            "metodo": "Compare primeiro a população, a infraestrutura de água e esgoto e o perfil econômico. "
                      "O perfil econômico considera lavouras e pessoal ocupado. "
                      "Mesmo ano de referência (exceto Censo de esgoto/água/lixo e cadastro CNES, que usam a edição mais recente disponível). "
                      "Gastos pagos em reais nominais. População do IBGE sem interpolação. Educação infantil usa a subfunção 365 e matrículas municipais. "
                      "Consultas aprovadas por local de atendimento nos meses de Taquarituba. Só entram cidades com lançamentos em todos esses meses. "
                      "A oferta regional pode atrair moradores de fora. Diferenças de rede e de serviços "
                      "impedem interpretar gastos isolados como medidas de eficiência."}
