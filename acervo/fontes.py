"""Fontes de dados de transparência de Taquarituba/SP.

Cada fonte sabe:
  - quais "escopos" baixar por padrão (um mês, um ano...);
  - baixar um escopo, devolvendo os bytes brutos (guardados para auditoria);
  - limpar os bytes brutos em uma lista de (chave, dados).

Os dados limpos sempre têm os campos comuns: data (AAAA-MM-DD), valor (float ou None),
orgao, pessoa (fornecedor/contratado), titulo (resumo de uma linha) e link (origem).
Para adicionar uma fonte nova, crie uma classe com a mesma interface e registre em FONTES.
"""
import datetime as dt
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .novas_fontes import baixar_url  # noqa: F401 (uma implementação só, usada por todas as fontes)
from .novas_fontes import PNCP_API, paginar_pncp, sem_repetidas
from .servicos import Atendimentos, Escola, Servidores, Sinisa, baixar_consultas, limpar_consultas
from .novas_fontes import (
    CNESEstabelecimentos,
    DiarioOficial,
    DiarioOficialItai,
    EmendasFederais,
    FNDEPnae,
    IBGEDomicilios,
    IBGEIpca,
    LegislacaoMunicipal,
    LicitacoesItai,
    LicitacoesMunicipais,
    PNCPAditivos,
    PNCPAtas,
    SinisaAgua,
    SinisaResiduos,
    TCEResumoRegional,
    TesouroFiscal,
)
from .tce_detalhe import TCEDespesasDetalhe
from .fontes_extra import CNPJ_MUNICIPIO, TCEObras, Transferegov, TSEEleicoes
from .taquarituba_fontes import (
    CamaraProposicoes,
    CamaraServidores,
    FNDEPnate,
    IBGEDemografia,
    IBGEEconomiaAgro,
    MDSProtecaoSocial,
    PNCPItens,
    PrefeituraConcursos,
    SinisaDrenagem,
    TCEIegm,
)

MUNICIPIO_TCE = "taquarituba"
CNPJ_PREFEITURA = "46634218000107"
USER_AGENT = "acervo-transparencia/1.0 (coleta de dados abertos)"


# ---------------------------------------------------------------- utilidades

def limpar_texto(s):
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s or None


def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()


def valor_br(s):
    """'1.462,69' -> 1462.69 ; '4920,00' -> 4920.0 ; '-676.081,77' -> -676081.77"""
    if s in (None, ""):
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace(".", "").replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def data_br(s):
    """'26/10/2026' -> '2026-10-26'"""
    try:
        return dt.datetime.strptime(s.strip(), "%d/%m/%Y").date().isoformat()
    except (ValueError, AttributeError):
        return None


def data_iso(s):
    return s[:10] if s else None


def formatar_cnpj(d):
    d = re.sub(r"\D", "", d or "")
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    return d or None


def mascarar_cpf(d):
    """Mostra só os 6 dígitos do meio, como o Portal da Transparência federal."""
    d = re.sub(r"\D", "", d or "")
    if len(d) == 11:
        return f"***.{d[3:6]}.{d[6:9]}-**"
    return None


def numerar_repetidas(itens):
    """Garante chave única: a 2a ocorrência da mesma chave vira 'chave#2' e assim por diante."""
    vistos, saida = {}, []
    for chave, dados in itens:
        n = vistos.get(chave, 0) + 1
        vistos[chave] = n
        saida.append((chave if n == 1 else f"{chave}#{n}", dados))
    return saida


MESES = {m: i for i, m in enumerate(
    ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto",
     "setembro", "outubro", "novembro", "dezembro"], 1)}


# ---------------------------------------------------------------- TCE-SP

class _TCE:
    """API aberta do TCE-SP: transparencia.tce.sp.gov.br/api/json/<tipo>/<municipio>/<ano>/<mes>"""
    tipo = ""
    publicador = "Tribunal de Contas do Estado de São Paulo (TCE-SP)"
    periodicidade = "mensal, com atraso de cerca de 1 a 2 meses"

    def escopos_padrao(self, hoje, desde=None):
        anos = range(desde, hoje.year + 1) if desde else ([hoje.year - 1, hoje.year] if hoje.month <= 4 else [hoje.year])
        return [f"{a}-{m:02d}" for a in anos for m in range(1, 13) if (a, m) <= (hoje.year, hoje.month)]

    def url(self, escopo):
        ano, mes = escopo.split("-")
        return f"https://transparencia.tce.sp.gov.br/api/json/{self.tipo}/{MUNICIPIO_TCE}/{ano}/{int(mes)}"

    def baixar(self, escopo):
        return baixar_url(self.url(escopo)) or b"[]"

    def link(self, escopo):
        return f"https://transparencia.tce.sp.gov.br/municipio/{MUNICIPIO_TCE}"


class TCEDespesas(_TCE):
    id = "tce_despesas"
    nome = "Despesas (empenhos, liquidações e pagamentos)"
    descricao = ("Cada linha é um evento de despesa de um órgão municipal (Prefeitura, Câmara, previdência): "
                 "empenho, reforço, anulação, liquidação ou pagamento, com fornecedor e valor.")
    tipo = "despesas"

    def limpar(self, escopo, bruto):
        itens = []
        for r in json.loads(bruto.decode("utf-8")):
            ident = limpar_texto(r.get("id_fornecedor")) or ""
            partes = [p.strip() for p in ident.split(" - ")]
            if partes and partes[0] == "CNPJ":
                tipo_pessoa, doc = "PJ", formatar_cnpj(partes[-1])
            elif partes and partes[0] == "CPF":
                tipo_pessoa, doc = "PF", mascarar_cpf(partes[-1])
            elif "FÍSICA" in ident.upper() or "FISICA" in sem_acento(ident).upper():
                # O TCE já publica pessoa física com um código, não com o CPF
                tipo_pessoa, doc = "PF", f"código TCE {partes[-1]}" if partes else None
            else:
                tipo_pessoa, doc = None, ident or None
            orgao = limpar_texto(r.get("orgao"))
            evento = limpar_texto(r.get("evento"))
            data = data_br(r.get("dt_emissao_despesa"))
            valor = valor_br(r.get("vl_despesa"))
            fornecedor = limpar_texto(r.get("nm_fornecedor"))
            d = {
                "data": data, "valor": valor, "orgao": orgao, "pessoa": fornecedor,
                "titulo": f"{evento} · empenho {r.get('nr_empenho')} · {fornecedor or 'sem fornecedor'}",
                "evento": evento, "empenho": limpar_texto(r.get("nr_empenho")),
                "fornecedor_tipo": tipo_pessoa, "fornecedor_documento": doc,
                "competencia": escopo, "link": self.link(escopo),
            }
            chave = f"{escopo}|{orgao}|{d['empenho']}|{evento}|{data}|{valor}"
            itens.append((chave, d))
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


class TCEReceitas(_TCE):
    id = "tce_receitas"
    nome = "Receitas arrecadadas"
    descricao = ("Arrecadação mensal por órgão, fonte de recurso e tipo de receita (impostos, repasses, "
                 "transferências). Valores negativos são deduções, como a parte do ICMS que vai para o FUNDEB.")
    tipo = "receitas"

    def limpar(self, escopo, bruto):
        itens = []
        ano, mes = escopo.split("-")
        for r in json.loads(bruto.decode("utf-8")):
            orgao = limpar_texto(r.get("orgao"))
            fonte = limpar_texto(r.get("ds_fonte_recurso"))
            aplic = limpar_texto(r.get("ds_cd_aplicacao_fixo"))
            alinea = limpar_texto(r.get("ds_alinea"))
            sub = limpar_texto(r.get("ds_subalinea"))
            valor = valor_br(r.get("vl_arrecadacao"))
            nome_receita = re.sub(r"^\d+\s*-\s*", "", sub or alinea or "") or "receita sem nome"
            d = {
                "data": f"{ano}-{mes}-01", "valor": valor, "orgao": orgao, "pessoa": None,
                "titulo": f"{nome_receita} · {fonte or ''}".strip(" ·"),
                "fonte_recurso": fonte, "codigo_aplicacao": aplic, "alinea": alinea, "subalinea": sub,
                "competencia": escopo, "link": self.link(escopo),
            }
            itens.append((f"{escopo}|{orgao}|{fonte}|{aplic}|{alinea}|{sub}", d))
        return numerar_repetidas(sorted(itens, key=lambda x: (x[0], x[1]["valor"] or 0)))


# ---------------------------------------------------------------- PNCP

class _PNCP:
    """API aberta de consulta do Portal Nacional de Contratações Públicas."""
    base = f"{PNCP_API}/consulta/v1"
    publicador = "Portal Nacional de Contratações Públicas (PNCP)"
    periodicidade = "diária (os órgãos publicam quando assinam ou abrem a compra)"
    ibge = "3553807"
    municipio = "Taquarituba"

    @property
    def cnpj(self):
        return CNPJ_MUNICIPIO[self.ibge]

    def escopos_padrao(self, hoje, desde=None):
        if desde:
            return [str(a) for a in range(max(desde, 2021), hoje.year + 1)]
        return [str(hoje.year - 1), str(hoje.year)] if hoje.month == 1 else [str(hoje.year)]

    def paginar(self, endpoint, params):
        return paginar_pncp(endpoint, params, self.base)

    @staticmethod
    def periodo(escopo):
        hoje = dt.date.today().strftime("%Y%m%d")
        return f"{escopo}0101", min(f"{escopo}1231", hoje)


class PNCPContratos(_PNCP):
    id = "pncp_contratos"
    nome = "Contratos da Prefeitura"
    descricao = "Contratos e empenhos com força de contrato publicados pela Prefeitura no PNCP, com objeto, fornecedor, valor e vigência."

    def baixar(self, escopo):
        ini, fim = self.periodo(escopo)
        dados = self.paginar("contratos", {"dataInicial": ini, "dataFinal": fim, "cnpjOrgao": self.cnpj})
        return json.dumps(dados, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        itens = []
        for c in json.loads(bruto.decode("utf-8")):
            pf = c.get("tipoPessoa") == "PF"
            doc = mascarar_cpf(c.get("niFornecedor")) if pf else formatar_cnpj(c.get("niFornecedor"))
            fornecedor = limpar_texto(c.get("nomeRazaoSocialFornecedor"))
            objeto = limpar_texto(c.get("objetoContrato"))
            d = {
                "data": data_iso(c.get("dataAssinatura")),
                "valor": c.get("valorGlobal") if c.get("valorGlobal") is not None else c.get("valorInicial"),
                "orgao": limpar_texto((c.get("unidadeOrgao") or {}).get("nomeUnidade"))
                         or limpar_texto((c.get("orgaoEntidade") or {}).get("razaoSocial")),
                "pessoa": fornecedor,
                "titulo": f"Contrato {c.get('numeroContratoEmpenho')} · {fornecedor} · {(objeto or '')[:140]}",
                "numero": limpar_texto(c.get("numeroContratoEmpenho")),
                "processo": limpar_texto(c.get("processo")),
                "objeto": objeto,
                "tipo_contrato": limpar_texto((c.get("tipoContrato") or {}).get("nome")),
                "categoria": limpar_texto((c.get("categoriaProcesso") or {}).get("nome")),
                "fornecedor_tipo": c.get("tipoPessoa"), "fornecedor_documento": doc,
                "valor_inicial": c.get("valorInicial"), "valor_global": c.get("valorGlobal"),
                "valor_acumulado": c.get("valorAcumulado"),
                "ano_contrato": c.get("anoContrato"), "sequencial_contrato": c.get("sequencialContrato"),
                "cancelado": c.get("cancelado"),
                "valor_parcela": c.get("valorParcela"), "numero_parcelas": c.get("numeroParcelas"),
                "vigencia_inicio": data_iso(c.get("dataVigenciaInicio")),
                "vigencia_fim": data_iso(c.get("dataVigenciaFim")),
                "publicado_pncp": c.get("dataPublicacaoPncp"),
                "atualizado_pncp": c.get("dataAtualizacao"),
                "retificacao": c.get("numeroRetificacao"),
                "controle_pncp": c.get("numeroControlePNCP"),
                "controle_compra": c.get("numeroControlePncpCompra"),
                "informacao_complementar": limpar_texto(c.get("informacaoComplementar")),
                "link": f"https://pncp.gov.br/app/contratos/{self.cnpj}/{c.get('anoContrato')}/{c.get('sequencialContrato')}",
            }
            itens.append((c["numeroControlePNCP"], d))
        return sem_repetidas(sorted(itens, key=lambda x: x[0]), "contrato")


class PNCPLicitacoes(_PNCP):
    id = "pncp_licitacoes"
    nome = "Licitações e compras diretas"
    descricao = ("Pregões, concorrências, dispensas, inexigibilidades e outras contratações abertas pela Prefeitura "
                 "no PNCP, com objeto, modalidade, situação e valor estimado ou homologado.")
    modalidades = range(1, 14)

    def baixar(self, escopo):
        ini, fim = self.periodo(escopo)
        dados = []
        for cod in self.modalidades:
            dados += self.paginar("contratacoes/publicacao", {
                "dataInicial": ini, "dataFinal": fim, "cnpj": self.cnpj, "codigoModalidadeContratacao": cod})
        return json.dumps(dados, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        itens = []
        for c in json.loads(bruto.decode("utf-8")):
            objeto = limpar_texto(c.get("objetoCompra"))
            if objeto:
                objeto = objeto.strip("“”\"")
            modalidade = limpar_texto(c.get("modalidadeNome"))
            homolog = c.get("valorTotalHomologado")
            d = {
                "data": data_iso(c.get("dataPublicacaoPncp")),
                "valor": homolog if homolog else c.get("valorTotalEstimado"),
                "orgao": limpar_texto((c.get("unidadeOrgao") or {}).get("nomeUnidade"))
                         or limpar_texto((c.get("orgaoEntidade") or {}).get("razaoSocial")),
                "pessoa": None,
                "titulo": f"{modalidade} {c.get('numeroCompra')}/{c.get('anoCompra')} · {(objeto or '')[:160]}",
                "modalidade": modalidade, "numero": c.get("numeroCompra"), "ano": c.get("anoCompra"),
                "processo": limpar_texto(c.get("processo")),
                "objeto": objeto,
                "situacao": limpar_texto(c.get("situacaoCompraNome")),
                "srp_registro_de_precos": c.get("srp"),
                "modo_disputa": limpar_texto(c.get("modoDisputaNome")),
                "amparo_legal": limpar_texto((c.get("amparoLegal") or {}).get("nome")),
                "valor_estimado": c.get("valorTotalEstimado"), "valor_homologado": homolog,
                "abertura_propostas": c.get("dataAberturaProposta"),
                "encerramento_propostas": c.get("dataEncerramentoProposta"),
                "atualizado_pncp": c.get("dataAtualizacao"),
                "controle_pncp": c.get("numeroControlePNCP"),
                "sistema_origem": c.get("linkSistemaOrigem"),
                "informacao_complementar": limpar_texto(c.get("informacaoComplementar")),
                "link": f"https://pncp.gov.br/app/editais/{self.cnpj}/{c.get('anoCompra')}/{c.get('sequencialCompra')}",
            }
            itens.append((c["numeroControlePNCP"], d))
        return sem_repetidas(sorted(itens, key=lambda x: x[0]), "compra")


class IBGECidade:
    ibge = "3553807"
    id = "ibge_cidade"
    nome = "População e economia de Taquarituba"
    descricao = "Censo, estimativas de habitantes e PIB nominal. A data representa o ano de referência."
    publicador = "IBGE · SIDRA"
    periodicidade = "Anual para estimativas e PIB, censitária para o Censo"
    series = {
        "estimativa": (6579, 9324, "Pessoas", "População estimada"),
        "censo": (4709, 93, "Pessoas", "População no Censo"),
        "pib": (5938, 37, "Mil Reais", "PIB a preços correntes"),
    }

    def escopos_padrao(self, hoje, desde=None):
        # Cada consulta traz o histórico inteiro, inclusive revisões.
        return list(self.series)

    def url(self, escopo):
        tabela, variavel, *_ = self.series[escopo]
        return (f"https://servicodados.ibge.gov.br/api/v3/agregados/{tabela}/periodos/all/"
                f"variaveis/{variavel}?localidades=N6[{self.ibge}]")

    def baixar(self, escopo):
        return baixar_url(self.url(escopo))

    def limpar(self, escopo, bruto):
        _, variavel, unidade, nome = self.series[escopo]
        campo, = json.loads(bruto)
        resultado, = campo["resultados"]
        local, = resultado["series"]
        if (campo["id"] != str(variavel) or campo["unidade"] != unidade
                or local["localidade"]["id"] != self.ibge or not local["serie"]):
            raise ValueError("Série do IBGE inesperada ou vazia")
        itens = []
        for ano, numero in sorted(local["serie"].items()):
            if not re.fullmatch(r"[0-9]{4}", ano) or not numero.isdecimal() or int(numero) <= 0:
                raise ValueError(f"Observação inválida em {escopo} ({ano})")
            pib = escopo == "pib"
            medida = int(numero) * (1000 if pib else 1)
            texto = f"{medida:,}".replace(",", ".")
            itens.append((f"{escopo}-{ano}", {
                "data": f"{ano}-01-01", "ano": int(ano), "indicador": escopo,
                "medida": medida, "unidade": "BRL" if pib else "pessoas",
                "valor": None, "orgao": "IBGE", "pessoa": None,
                "titulo": f"{nome} · {ano} · " + ("R$ " + texto if pib else texto + " habitantes"),
                "link": self.url(escopo),
            }))
        return itens


class ContasAnuais:
    ibge = "3553807"
    id = "tesouro_dca"
    nome = "Contas anuais por área, pessoal e repasses"
    descricao = "Declaração das Contas Anuais, anexos I-C, I-D e I-E. Totais e subtotais se sobrepõem."
    publicador = "Tesouro Nacional · Siconfi"
    periodicidade = "Anual, após encerramento do exercício"
    receitas = {
        "TotalReceitas": "receita_bruta",
        "RO1.0.0.0.00.0.0": "receita_corrente",
        "RO1.1.0.0.00.0.0": "tributos_proprios",
        "RO1.1.1.2.50.0.0": "iptu",
        "RO1.1.1.2.53.0.0": "itbi",
        "RO1.1.1.4.51.0.0": "iss",
        "RO1.7.0.0.00.0.0": "transferencias_correntes",
        "RO1.7.1.0.00.0.0": "uniao_corrente",
        "RO1.7.1.1.51.0.0": "fpm",
        "RO1.7.1.3.00.0.0": "sus",
        "RO1.7.1.4.00.0.0": "fnde",
        "RO1.7.1.9.57.0.0": "emendas_pix",
        "RO1.7.2.0.00.0.0": "estado_corrente",
        "RO1.7.2.1.50.0.0": "icms",
        "RO1.7.2.1.51.0.0": "ipva",
        "RO2.0.0.0.00.0.0": "receita_capital",
        "RO2.1.0.0.00.0.0": "operacoes_credito",
        "RO2.4.1.0.00.0.0": "uniao_capital",
    }
    despesas = {
        "TotalDespesas": "pago",
        "DO3.0.00.00.00.00": "despesas_correntes",
        "DO3.1.00.00.00.00": "pessoal",
        "DO3.1.90.11.00.00": "vencimentos",
        "DO3.1.90.16.00.00": "variaveis",
        "DO3.3.50.00.00.00": "terceiro_setor",
        "DO4.0.00.00.00.00": "despesas_capital",
        "DO4.4.00.00.00.00": "investimentos",
        "DO4.6.00.00.00.00": "amortizacao_divida",
    }
    funcoes = {
        "01": "legislativa", "04": "administracao", "06": "seguranca",
        "08": "assistencia_social", "09": "previdencia", "10": "saude",
        "12": "educacao", "13": "cultura", "15": "urbanismo",
        "17": "saneamento", "18": "gestao_ambiental", "20": "agricultura",
        "26": "transporte", "27": "desporto_lazer", "28": "encargos_especiais",
    }

    def escopos_padrao(self, hoje, desde=None):
        return [str(a) for a in range(max(2022, desde or 2022), hoje.year)]

    def url(self, escopo):
        return ("https://apidatalake.tesouro.gov.br/ords/siconfi/tt/dca"
                f"?an_exercicio={int(escopo)}&id_ente={self.ibge}")

    def baixar(self, escopo):
        return baixar_url(self.url(escopo))

    def limpar(self, escopo, bruto):
        resposta = json.loads(bruto)
        if resposta["hasMore"] or resposta["count"] != len(resposta["items"]):
            raise ValueError("Resposta DCA incompleta, revisar paginação")
        itens = {}
        for r in resposta["items"]:
            if str(r["exercicio"]) != escopo or str(r["cod_ibge"]) != self.ibge:
                raise ValueError("Exercício ou município incorreto")
            anexo, coluna, codigo = r["anexo"], r["coluna"], r["cod_conta"]
            conta = limpar_texto(r["conta"])
            chave = None
            if anexo == "DCA-Anexo I-C":
                if coluna == "Receitas Brutas Realizadas":
                    chave = self.receitas.get(codigo)
                elif coluna == "Deduções - FUNDEB" and codigo == "RO1.7.1.0.00.0.0":
                    chave = "deducao_fundeb"
            elif coluna == "Despesas Pagas":
                if anexo == "DCA-Anexo I-D":
                    chave = self.despesas.get(codigo)
                elif anexo == "DCA-Anexo I-E":
                    funcao = conta.split(" ")[0]
                    chave = self.funcoes.get(funcao)
                    if re.fullmatch(r"(10|12|17)\.[0-9]{3}", funcao):
                        chave = self.funcoes[funcao[:2]] + "_" + funcao[-3:]
                    # Demais linhas do anexo, para a conferência com o TCE por função e subfunção
                    # (/api/gastos). Nomes genéricos, para não mudar as chaves que já existiam.
                    elif not chave and re.fullmatch(r"[0-9]{2}", funcao):
                        chave = f"funcao_{funcao}"
                    elif not chave and re.fullmatch(r"[0-9]{2}\.[0-9]{3}", funcao):
                        chave = f"subfuncao_{funcao[:2]}_{funcao[-3:]}"
                    elif not chave and re.fullmatch(r"FU[0-9]{2}", funcao):
                        chave = f"funcao_{funcao[2:]}_demais_subfuncoes"
                    elif conta == "Despesas Exceto Intraorçamentárias":
                        chave = "despesas_exceto_intra"
                    elif conta == "Despesas Intraorçamentárias":
                        chave = "despesas_intra"
            if not chave:
                continue
            if chave in itens or not isinstance(r["valor"], (int, float)):
                raise ValueError(f"Conta duplicada ou inválida: {chave}")
            itens[chave] = {
                "data": escopo + "-12-31", "ano": int(escopo), "indicador": chave,
                "medida": r["valor"], "unidade": "BRL", "valor": None,
                "orgao": r["instituicao"], "pessoa": None, "anexo": anexo,
                "coluna": coluna, "codigo": codigo, "conta": conta,
                "titulo": f"{escopo} · {coluna} · {conta}", "link": self.url(escopo),
            }
        if not {"pago", "receita_bruta", "educacao", "saude", "pessoal", "uniao_corrente"} <= itens.keys():
            raise ValueError("DCA ausente ou incompleta")
        return [(escopo + "-" + k, v) for k, v in sorted(itens.items())]


class Esgoto:
    ibge = "3553807"
    id = "ibge_esgoto"
    nome = "Esgotamento sanitário dos moradores"
    descricao = "Moradores em domicílios particulares permanentes ocupados, por tipo de esgotamento."
    publicador = "IBGE · Censo Demográfico"
    periodicidade = "Censitária"

    def escopos_padrao(self, hoje, desde=None):
        return ["censo"]

    def url(self, escopo):
        return ("https://servicodados.ibge.gov.br/api/v3/agregados/9397/periodos/all/"
                f"variaveis/382?localidades=N6[{self.ibge}]&classificacao=11558[all]")

    def baixar(self, escopo):
        return baixar_url(self.url(escopo))

    def limpar(self, escopo, bruto):
        campo, = json.loads(bruto)
        if campo["id"] != "382" or campo["unidade"] != "Pessoas":
            raise ValueError("Variável de saneamento inválida")
        itens = {}
        for r in campo["resultados"]:
            classe, = [c for c in r["classificacoes"] if c["id"] == "11558"]
            (codigo, nome), = classe["categoria"].items()
            local, = r["series"]
            if classe["id"] != "11558" or local["localidade"]["id"] != self.ibge:
                raise ValueError("Classificação ou localidade inválida")
            for ano, n in local["serie"].items():
                if n == "-":
                    continue
                chave = ano + "-" + codigo
                if chave in itens or not n.isdecimal() or not re.fullmatch("[0-9]{4}", ano):
                    raise ValueError("Série censitária inválida")
                itens[chave] = {
                    "data": ano + "-01-01", "ano": int(ano), "indicador": codigo,
                    "medida": int(n), "unidade": "pessoas", "valor": None,
                    "orgao": "IBGE", "pessoa": None, "conta": nome,
                    "titulo": f"{ano} · {nome} · {n} moradores", "link": self.url(escopo),
                }
        if not itens or any(ano + "-" + k not in itens for ano in {x[:4] for x in itens}
                            for k in ("46292", "46290")):
            raise ValueError("Censo incompleto")
        return sorted(itens.items())


VIZINHOS = {"3521804": "Itaí", "3515400": "Fartura", "3553005": "Taguaí"}
SOMENTE_HISTORICO = {"itai_diario", "itai_licitacoes"}


class _CNESRegional(CNESEstabelecimentos):
    detalhar = False


class _FNDEPnaeRegional(FNDEPnae):
    detalhar = False


class _EmendasRegional(EmendasFederais):
    detalhar = False


class _FNDEPnateRegional(FNDEPnate):
    detalhar = False


class Regiao:
    id = "regiao"
    nome = "Municípios vizinhos · indicadores comparáveis"
    descricao = "Dados separados por município, sem inclusão nos totais de Taquarituba."
    publicador = "IBGE, Inep, Tesouro Nacional, SINISA, FNDE, CGU, MDS, TCE-SP, PNCP, Transferegov, TSE e DATASUS"
    periodicidade = "Conforme cada série"
    tipos = {"dca": ContasAnuais, "pop": IBGECidade, "escola": Escola,
             "sinisa": Sinisa, "sinisa_agua": SinisaAgua, "sinisa_residuos": SinisaResiduos,
             "esgoto": Esgoto, "domicilios": IBGEDomicilios, "fiscal": TesouroFiscal,
             "cnes": _CNESRegional, "pnae": _FNDEPnaeRegional, "emendas": _EmendasRegional,
             "tce": TCEResumoRegional,
             # Mesmas bases de Taquarituba, guardadas para consulta. Ainda não entram na página /regiao.
             "iegm": TCEIegm, "drenagem": SinisaDrenagem, "pnate": _FNDEPnateRegional,
             "mds": MDSProtecaoSocial, "demografia": IBGEDemografia, "economia": IBGEEconomiaAgro,
             "obras": TCEObras, "transferegov": Transferegov, "eleicoes": TSEEleicoes,
             "pncp_contratos": PNCPContratos, "pncp_licitacoes": PNCPLicitacoes}

    # Obras e planos de transferência seguem abertos por anos: o corte de 2022 esconderia obra antiga
    # ainda em execução ou paralisada.
    sem_corte_de_ano = {"obras", "transferegov"}

    # CEMPRE antigo termina em 2021. Equipamentos do SUAS têm data de atualização cadastral, e o corte de 2022
    # deixaria a lista dos vizinhos pela metade.
    sem_uso_regional = {("economia", "cempre"), ("mds", "equipamentos")}

    def escopos_padrao(self, hoje, desde=None):
        escopos = []
        for tipo, classe in self.tipos.items():
            periodos = (["estimativa", "censo", "pib"] if tipo == "pop" else
                        classe().escopos_padrao(hoje, desde))
            # O grupo regional começa em 2022 (ver limpar): não pede o que seria descartado inteiro.
            # O corte por ano vale só para o IEG-M. Em outros tipos o período pode ser um código, não um ano.
            periodos = [p for p in periodos if (tipo, p) not in self.sem_uso_regional
                        and not (tipo == "iegm" and int(p) < 2022)]
            escopos.extend(f"{cod}-{tipo}-{p}" for cod in VIZINHOS for p in periodos)
        return escopos + ["consultas"]

    def origem(self, escopo):
        cod, tipo, p = escopo.split("-", 2)
        fonte = self.tipos[tipo]()
        fonte.ibge = cod
        fonte.municipio = VIZINHOS[cod]
        return fonte, p

    def baixar(self, escopo):
        if escopo == "consultas":
            return baixar_consultas(VIZINHOS)
        fonte, periodo = self.origem(escopo)
        return fonte.baixar(periodo)

    def limpar(self, escopo, bruto):
        if escopo == "consultas":
            return limpar_consultas(VIZINHOS, bruto)
        fonte, periodo = self.origem(escopo)
        itens = []
        for chave, d in fonte.limpar(periodo, bruto):
            if not d.get("data"):
                raise ValueError(f"Registro regional sem data em {escopo}: {chave}")
            ano = int(d["data"][:4])
            if ano < 2022 and escopo.split("-", 2)[1] not in self.sem_corte_de_ano:
                continue
            if d.get("valor") is not None:
                # Valor em reais de um vizinho não pode entrar nas somas de /api/registros e /api/resumo.
                d["valor_origem"], d["valor"] = d["valor"], None
            d.update(ano=ano, municipio_ibge=fonte.ibge, municipio=fonte.municipio,
                     origem=fonte.id, titulo=fonte.municipio+" · "+d["titulo"])
            itens.append((f"{escopo}-{chave}", d))
        return itens


FONTES = {f.id: f for f in (
    TCEDespesas(), TCEDespesasDetalhe(), TCEReceitas(), PNCPContratos(), PNCPLicitacoes(), PNCPAtas(), PNCPAditivos(), PNCPItens(),
    IBGECidade(), IBGEIpca(), IBGEDemografia(), IBGEEconomiaAgro(), ContasAnuais(), TesouroFiscal(),
    Esgoto(), IBGEDomicilios(), Atendimentos(), CNESEstabelecimentos(), Escola(), FNDEPnae(), FNDEPnate(),
    Servidores(), CamaraServidores(), CamaraProposicoes(), PrefeituraConcursos(),
    Sinisa(), SinisaAgua(), SinisaResiduos(), SinisaDrenagem(),
    DiarioOficial(), LicitacoesMunicipais(), LegislacaoMunicipal(), DiarioOficialItai(), LicitacoesItai(),
    EmendasFederais(), TCEIegm(), MDSProtecaoSocial(), TCEObras(), Transferegov(), TSEEleicoes(), Regiao(),
)}
