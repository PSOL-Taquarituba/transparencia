"""Novas fontes oficiais determinísticas: IPCA, Siconfi RGF/RREO, PNCP Atas/Aditivos,
Portais Municipais (Diário Oficial, Licitações, Legislação), CNES e Emendas CGU.

Somente biblioteca padrão do Python 3.
"""
import concurrent.futures
import csv
import datetime as dt
import hashlib
import html
import http.client
import io
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict

_CACHE_ZIP = {}


def _baixar_zip_cache(url, accept="*/*", timeout=180):
    if url not in _CACHE_ZIP:
        _CACHE_ZIP[url] = baixar_url(url, accept=accept, timeout=timeout)
    return _CACHE_ZIP[url]

CNPJ_PREFEITURA = "46634218000107"
USER_AGENT = "acervo-transparencia/1.0 (coleta de dados abertos)"


# Hosts que esgotaram as tentativas respondendo 429 ou 503 nesta fonte. Os pedidos seguintes ao mesmo host
# fazem uma tentativa só, até um deles dar certo, para uma origem fora do ar não segurar a trava de coleta por horas.
_HOSTS_EM_LIMITE = set()


def liberar_hosts():
    """Chamado no início de cada fonte: uma origem que falhou numa fonte volta a ter todas as tentativas."""
    _HOSTS_EM_LIMITE.clear()


def espera_limite(retry_after, tentativa):
    """Segundos de espera quando a origem responde 429 (limite de pedidos).
    Respeita o cabeçalho Retry-After em segundos, com teto de 2 minutos. Sem ele, espera 20s, 40s, 60s..."""
    try:
        return min(120, max(1, int(str(retry_after).strip())))
    except (TypeError, ValueError):
        return min(120, 20 * (tentativa + 1))


def baixar_url(url, params=None, tentativas=5, timeout=120, accept="application/json", *, aceitar_404=True):
    """GET com novas tentativas. Retorna None para 204 e, quando permitido, 404."""
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    host = urllib.parse.urlsplit(url).netloc
    if host in _HOSTS_EM_LIMITE:
        tentativas = 1
    ultimo, codigo = None, None
    for i in range(tentativas):
        espera, codigo = 3 * (i + 1), None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                corpo = None if r.status == 204 else r.read()
            _HOSTS_EM_LIMITE.discard(host)      # respondeu: volta a ter todas as tentativas
            return corpo
        except urllib.error.HTTPError as e:
            if e.code == 404 and not aceitar_404:
                raise RuntimeError(f"HTTP 404 em {url}") from e
            if e.code in (204, 404):
                return None
            ultimo, codigo = f"HTTP {e.code} em {url}", e.code
            if e.code == 429:
                espera = max(espera, espera_limite(e.headers.get("Retry-After"), i))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.IncompleteRead) as e:
            ultimo = f"{type(e).__name__}: {e} em {url}"
        if i + 1 < tentativas:
            time.sleep(espera)
    if codigo in (429, 503):
        _HOSTS_EM_LIMITE.add(host)
    raise RuntimeError(f"falha ao baixar ({ultimo})")


def limpar_texto(s):
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s or None


def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()


def valor_br(s):
    if s in (None, ""):
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace(".", "").replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def data_iso(s):
    if not s:
        return None
    s = str(s).strip()
    return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else None


def data_plausivel(*candidatas, ano_min=1900, hoje=None):
    """Primeira data válida entre as candidatas, na ordem dada, ou None.

    Os portais municipais trazem datas digitadas à mão com erro (0000-00-00, 1019 por 2019, 2202 por 2022).
    Só passa data que existe no calendário, de ano_min até o fim do ano seguinte ao atual
    (sessões de licitação são marcadas com antecedência). Nenhuma data é corrigida ou inventada."""
    limite = (hoje or dt.date.today()).year + 1
    for s in candidatas:
        iso = data_iso(s)
        if not iso:
            continue
        try:
            ano = dt.date.fromisoformat(iso).year
        except ValueError:
            continue
        if ano_min <= ano <= limite:
            return iso
    return None


def data_recusada(aceita, *candidatas):
    """Texto das datas informadas pela origem que não foram aceitas como data do registro, para conferência."""
    fora = [str(s).strip()[:10] for s in candidatas if s and data_iso(s) != aceita and data_plausivel(s) is None]
    return ", ".join(dict.fromkeys(fora)) or None


def formatar_cnpj(d):
    d = re.sub(r"\D", "", d or "")
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    return d or None


def mascarar_cpf(d):
    d = re.sub(r"\D", "", d or "")
    if len(d) == 11:
        return f"***.{d[3:6]}.{d[6:9]}-**"
    return None


def numerar_repetidas(itens):
    vistos, saida = {}, []
    for chave, dados in itens:
        n = vistos.get(chave, 0) + 1
        vistos[chave] = n
        saida.append((chave if n == 1 else f"{chave}#{n}", dados))
    return saida


def sem_repetidas(itens, nome="item"):
    """Para origens com identificador único (PNCP, Câmara): a mesma linha vinda duas vezes, por sobreposição
    de páginas, conta uma vez só. Mesmo identificador com conteúdo diferente é erro: o período não é gravado
    e a coleta anterior continua valendo. (Fontes sem identificador, como o TCE, continuam usando
    numerar_repetidas, porque lá duas linhas iguais podem ser dois lançamentos.)"""
    vistos, saida = {}, []
    for chave, dados in itens:
        if chave in vistos:
            if vistos[chave] != dados:
                raise ValueError(f"{nome} {chave} veio duas vezes com conteúdo diferente (paginação instável?)")
            continue
        vistos[chave] = dados
        saida.append((chave, dados))
    return saida


PNCP_API = "https://www.pncp.gov.br/api"


def paginar_pncp(endpoint, params, base=f"{PNCP_API}/consulta/v1"):
    """Todas as páginas de uma consulta do PNCP. Confere a quantidade com o totalRegistros anunciado
    pela própria API: página que falta ou que vem repetida vira erro, não período incompleto gravado."""
    out, pag, anunciado = [], 1, None
    vistas = set()
    controles = set()
    campo = "numeroControlePNCPAta" if endpoint == "atas" else "numeroControlePNCP"
    while True:
        b = baixar_url(f"{base}/{endpoint}", {**params, "pagina": pag, "tamanhoPagina": 50},
                       aceitar_404=False)
        if b is None and pag == 1:
            break
        if not b:
            raise ValueError(f"PNCP: página {pag} vazia em {endpoint}")
        j = json.loads(b.decode("utf-8"))
        if not isinstance(j, dict) or not isinstance(j.get("data"), list):
            raise ValueError(f"PNCP: página {pag} sem lista de dados em {endpoint}")
        assinatura = hashlib.sha256(json.dumps(j["data"], sort_keys=True).encode()).digest()
        if assinatura in vistas:
            raise ValueError(f"PNCP: página repetida em {endpoint}")
        vistas.add(assinatura)
        if j.get("numeroPagina", pag) != pag:
            raise ValueError(f"PNCP: página diferente da solicitada em {endpoint}, esperada {pag}")
        # Uma página pode repetir apenas parte da anterior e ainda fechar o total anunciado.
        for registro in j["data"]:
            controle = registro.get(campo) if isinstance(registro, dict) else None
            if not isinstance(controle, str) or not controle.strip():
                raise ValueError(f"PNCP: registro sem {campo} em {endpoint}, página {pag}")
            controle = controle.strip()
            if controle in controles:
                raise ValueError(f"PNCP: controle repetido em {endpoint}, página {pag}: {controle}")
            controles.add(controle)
        if anunciado is not None and j.get("totalRegistros", anunciado) != anunciado:
            raise ValueError(f"PNCP: total mudou durante a consulta em {endpoint}")
        if anunciado is None and isinstance(j.get("totalRegistros"), int):
            anunciado = j["totalRegistros"]
        out += j["data"]
        if not j.get("paginasRestantes"):
            break
        if not j["data"] or (anunciado is not None and len(out) >= anunciado):
            raise ValueError(f"PNCP: paginação inconsistente em {endpoint}")
        pag += 1
    if anunciado is not None and len(out) != anunciado:
        raise ValueError(f"PNCP anunciou {anunciado} registros em {endpoint} e entregou {len(out)}; "
                         f"consulta incompleta não é gravada")
    return out


# ---------------------------------------------------------------- IBGE IPCA

class IBGEIpca:
    id = "ibge_ipca"
    nome = "IPCA nacional (deflator de séries)"
    descricao = "Número-índice mensal e média anual do IPCA (base dez/1993 = 100) para correção pela inflação."
    publicador = "IBGE · SIDRA"
    periodicidade = "Mensal (média anual calculada com 12 meses)"

    def escopos_padrao(self, hoje, desde=None):
        return ["serie"]

    def url(self, escopo="serie"):
        ano_fim = max(2026, dt.date.today().year)
        return (f"https://servicodados.ibge.gov.br/api/v3/agregados/1737/periodos/"
                f"200201-{ano_fim}12/variaveis/2266?localidades=N1[all]")

    def baixar(self, escopo):
        return baixar_url(self.url(escopo))

    def limpar(self, escopo, bruto):
        campo, = json.loads(bruto)
        resultado, = campo["resultados"]
        local, = resultado["series"]
        if campo["id"] != "2266" or local["localidade"]["id"] != "1" or not local["serie"]:
            raise ValueError("Série do IPCA inesperada ou vazia")
        por_ano = {}
        for ym, val in sorted(local["serie"].items()):
            if not re.fullmatch(r"[0-9]{6}", ym) or val in ("-", "...", "X", None, ""):
                continue
            por_ano.setdefault(ym[:4], {})[ym[4:]] = float(val)
        itens = []
        link = self.url(escopo)
        for ano, meses in sorted(por_ano.items()):
            if len(meses) == 12:
                media = round(sum(meses.values()) / 12, 4)
                itens.append((f"media-{ano}", {
                    "data": f"{ano}-01-01", "ano": int(ano), "indicador": "ipca_media_anual",
                    "conta": "IPCA médio anual (base dez/1993 = 100)",
                    "medida": media, "unidade": "indice", "meses": 12,
                    "valor": None, "orgao": "IBGE", "pessoa": None,
                    "titulo": f"IPCA médio anual · {ano} · {media:.2f}".replace(".", ","),
                    "link": link,
                }))
            if int(ano) >= 2022:
                ultimo_mes = max(meses)
                v = round(meses[ultimo_mes], 4)
                comp = f"{ano}-{ultimo_mes}"
                itens.append((f"mes-{ano}{ultimo_mes}", {
                    "data": f"{comp}-01", "ano": int(ano), "competencia": comp,
                    "indicador": "ipca_mes",
                    "conta": "IPCA mensal (base dez/1993 = 100)",
                    "medida": v, "unidade": "indice",
                    "valor": None, "orgao": "IBGE", "pessoa": None,
                    "titulo": f"IPCA mensal · {comp} · {v:.2f}".replace(".", ","),
                    "link": link,
                }))
        if not any(d["indicador"] == "ipca_media_anual" for _, d in itens):
            raise ValueError("Série do IPCA sem ano completo")
        return itens


# ---------------------------------------------------------------- Tesouro RGF + RREO

class TesouroFiscal:
    ibge = "3553807"
    municipio = "Taquarituba"
    id = "tesouro_fiscal"
    nome = "Limites fiscais (RGF) e execução orçamentária (RREO)"
    descricao = ("Receita Corrente Líquida, despesa com pessoal (LRF), dívida consolidada, caixa, "
                 "passivo atuarial e LOA inicial vs. execução bimestral do Siconfi.")
    publicador = "Tesouro Nacional · Siconfi"
    periodicidade = "Quadrimestral (RGF) e bimestral (RREO)"

    def escopos_padrao(self, hoje, desde=None):
        return [str(a) for a in range(max(2022, desde or 2022), hoje.year + 1)]

    @staticmethod
    def _siconfi(endpoint, params):
        b = baixar_url(f"https://apidatalake.tesouro.gov.br/ords/siconfi/tt/{endpoint}", params)
        if not b:
            return []
        j = json.loads(b.decode("utf-8"))
        if j.get("hasMore") or j.get("count") != len(j.get("items", [])):
            raise ValueError(f"Resposta Siconfi {endpoint} incompleta (paginada)")
        return j.get("items", [])

    def baixar(self, escopo):
        ano = int(escopo)
        encerrado = ano < dt.date.today().year
        rgf_01, rgf_02, rgf_per = [], [], None
        periodos_rgf = [("Q", 3, "RGF")] if encerrado else [("Q", 3, "RGF"), ("Q", 2, "RGF"), ("Q", 1, "RGF")]
        for per, nr, demo in periodos_rgf:
            a1 = self._siconfi("rgf", {
                "an_exercicio": ano, "in_periodicidade": per, "nr_periodo": nr,
                "co_tipo_demonstrativo": demo, "no_anexo": "RGF-Anexo 01",
                "co_esfera": "M", "co_poder": "E", "id_ente": self.ibge,
            })
            if a1:
                a2 = self._siconfi("rgf", {
                    "an_exercicio": ano, "in_periodicidade": per, "nr_periodo": nr,
                    "co_tipo_demonstrativo": demo, "no_anexo": "RGF-Anexo 02",
                    "co_esfera": "M", "co_poder": "E", "id_ente": self.ibge,
                })
                rgf_01, rgf_02, rgf_per = a1, a2, f"{nr}{per}"
                break
        if not rgf_01 and encerrado:
            a1 = self._siconfi("rgf", {
                "an_exercicio": ano, "in_periodicidade": "S", "nr_periodo": 2,
                "co_tipo_demonstrativo": "RGF Simplificado", "no_anexo": "RGF-Anexo 01",
                "co_esfera": "M", "co_poder": "E", "id_ente": self.ibge,
            })
            if a1:
                a2 = self._siconfi("rgf", {
                    "an_exercicio": ano, "in_periodicidade": "S", "nr_periodo": 2,
                    "co_tipo_demonstrativo": "RGF Simplificado", "no_anexo": "RGF-Anexo 02",
                    "co_esfera": "M", "co_poder": "E", "id_ente": self.ibge,
                })
                rgf_01, rgf_02, rgf_per = a1, a2, "2S"

        rreo_01, rreo_per = [], None
        periodos_rreo = [6] if encerrado else [6, 5, 4, 3, 2, 1]
        for bim in periodos_rreo:
            r1 = self._siconfi("rreo", {
                "an_exercicio": ano, "nr_periodo": bim,
                "co_tipo_demonstrativo": "RREO", "no_anexo": "RREO-Anexo 01",
                "co_esfera": "M", "id_ente": self.ibge,
            })
            if r1:
                rreo_01, rreo_per = r1, f"{bim}B"
                break

        if not rgf_01 and not rreo_01 and not encerrado:
            return json.dumps({"vazio": True, "exercicio": ano, "ibge": self.ibge}).encode("utf-8")

        return json.dumps({
            "exercicio": ano, "ibge": self.ibge, "encerrado": encerrado,
            "rgf_periodo": rgf_per, "rreo_periodo": rreo_per,
            "rgf_01": rgf_01, "rgf_02": rgf_02, "rreo_01": rreo_01,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        d = json.loads(bruto.decode("utf-8"))
        if d.get("vazio"):
            return []
        if str(d.get("exercicio")) != escopo or str(d.get("ibge")) != self.ibge:
            raise ValueError("Exercício ou município incorreto no Siconfi fiscal")

        ano = int(escopo)
        rgf_per = d.get("rgf_periodo") or ""
        rreo_per = d.get("rreo_periodo") or ""
        link_rgf = (f"https://apidatalake.tesouro.gov.br/ords/siconfi/tt/rgf?an_exercicio={ano}"
                    f"&co_esfera=M&co_poder=E&id_ente={self.ibge}")
        link_rreo = (f"https://apidatalake.tesouro.gov.br/ords/siconfi/tt/rreo?an_exercicio={ano}"
                     f"&co_esfera=M&id_ente={self.ibge}")

        achados = {}

        def registrar(chave, nome, val, unidade, anexo, coluna, codigo, orgao, per_ref, link):
            if val is None or not isinstance(val, (int, float)):
                return
            achados[chave] = {
                "data": f"{escopo}-12-31", "ano": ano, "indicador": chave,
                "conta": nome, "medida": round(float(val), 2), "unidade": unidade,
                "valor": None, "orgao": orgao or "Prefeitura Municipal", "pessoa": None,
                "anexo": anexo, "coluna": coluna, "codigo": codigo,
                "periodo_referencia": per_ref,
                "titulo": f"{escopo} ({per_ref}) · {nome}", "link": link,
            }

        for r in d.get("rgf_01", []):
            if str(r.get("cod_ibge")) != self.ibge:
                continue
            cc, col = r.get("cod_conta"), r.get("coluna") or ""
            org = limpar_texto(r.get("instituicao"))
            if cc == "ReceitaCorrenteLiquidaLimiteLegal" and col == "Valor":
                registrar("rcl", "Receita Corrente Líquida (RCL)", r.get("valor"), "BRL", r["anexo"], col, cc, org, rgf_per, link_rgf)
            elif cc == "ReceitaCorrenteLiquidaAjustada" and col == "Valor":
                registrar("rcl_ajustada", "RCL Ajustada (limites LRF)", r.get("valor"), "BRL", r["anexo"], col, cc, org, rgf_per, link_rgf)
            elif cc == "DespesaComPessoalTotal" and col == "Valor":
                registrar("dtp", "Despesa Total com Pessoal (Executivo)", r.get("valor"), "BRL", r["anexo"], col, cc, org, rgf_per, link_rgf)
            elif cc == "DespesaComPessoalTotal" and "%" in col:
                registrar("dtp_pct_rcl", "Despesa com Pessoal sobre a RCL Ajustada", r.get("valor"), "%", r["anexo"], col, cc, org, rgf_per, link_rgf)

        if rgf_per.endswith("Q"):
            alvo_col_2 = f"Até o {rgf_per[:-1]}º Quadrimestre"
        elif rgf_per.endswith("S"):
            alvo_col_2 = f"Até o {rgf_per[:-1]}º Semestre"
        else:
            alvo_col_2 = ""
        mapa_rgf2 = {
            "DividaConsolidada": ("divida_consolidada", "Dívida Consolidada Bruta", "BRL"),
            "DividaConsolidadaLiquida": ("divida_consolidada_liquida", "Dívida Consolidada Líquida (DCL)", "BRL"),
            "PercentualDaDCLSobreARCL": ("dcl_pct_rcl", "Dívida Consolidada Líquida sobre RCL Ajustada", "%"),
            "DisponibilidadeDeCaixaBrutaAnexo02": ("caixa_bruto", "Disponibilidade de Caixa Bruta", "BRL"),
            "RGF2DisponibilidadeDeCaixa": ("caixa_liquido", "Disponibilidade de Caixa Líquida", "BRL"),
            "RGF2DividaConsolidadaPrevidenciariaPassivoAtuarial": ("passivo_atuarial_rpps", "Passivo Atuarial do RPPS", "BRL"),
            "RPNaoProcessadosDeExerciciosAnteriores": ("rp_nao_processados", "Restos a Pagar Não Processados (anteriores)", "BRL"),
            "PrecatoriosAPartirDe05052000": ("precatorios", "Precatórios (posteriores a 05/05/2000)", "BRL"),
        }
        for r in d.get("rgf_02", []):
            if str(r.get("cod_ibge")) != self.ibge:
                continue
            col = r.get("coluna") or ""
            if alvo_col_2 and col != alvo_col_2:
                continue
            cc = r.get("cod_conta")
            if cc in mapa_rgf2:
                chave, nome, unid = mapa_rgf2[cc]
                registrar(chave, nome, r.get("valor"), unid, r["anexo"], col, cc, limpar_texto(r.get("instituicao")), rgf_per, link_rgf)

        superavit_cand = {}
        deficit_cand = {}
        for r in d.get("rreo_01", []):
            if str(r.get("cod_ibge")) != self.ibge:
                continue
            cc, col = r.get("cod_conta"), r.get("coluna") or ""
            org = limpar_texto(r.get("instituicao"))
            if cc == "TotalReceitas" and col == "PREVISÃO INICIAL":
                registrar("loa_receita_prevista", "LOA · Receita Prevista Inicial", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalReceitas" and col == "Até o Bimestre (c)":
                registrar("rreo_receita_realizada", "RREO · Receita Realizada Acumulada", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "DOTAÇÃO INICIAL (d)":
                registrar("loa_dotacao_inicial", "LOA · Dotação Inicial", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "DOTAÇÃO ATUALIZADA (e)":
                registrar("loa_dotacao_atualizada", "LOA · Dotação Atualizada", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "DESPESAS EMPENHADAS ATÉ O BIMESTRE (f)":
                registrar("rreo_despesa_empenhada", "RREO · Despesa Empenhada Acumulada", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "DESPESAS LIQUIDADAS ATÉ O BIMESTRE (h)":
                registrar("rreo_despesa_liquidada", "RREO · Despesa Liquidada Acumulada", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "DESPESAS PAGAS ATÉ O BIMESTRE (j)":
                registrar("rreo_despesa_paga", "RREO · Despesa Paga Acumulada", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "TotalDespesas" and col == "INSCRITAS EM RESTOS A PAGAR NÃO PROCESSADOS (k)":
                registrar("rreo_rp_nao_processados", "RREO · Restos a Pagar Não Processados", r.get("valor"), "BRL", r["anexo"], col, cc, org, rreo_per, link_rreo)
            elif cc == "Superavit" and isinstance(r.get("valor"), (int, float)):
                superavit_cand[col] = (r["valor"], r["anexo"], org)
            elif cc == "Deficit" and isinstance(r.get("valor"), (int, float)):
                deficit_cand[col] = (r["valor"], r["anexo"], org)

        for col_pref in ("DESPESAS EMPENHADAS ATÉ O BIMESTRE (f)", "DESPESAS LIQUIDADAS ATÉ O BIMESTRE (h)", "Até o Bimestre (c)"):
            if col_pref in superavit_cand:
                v, an, org = superavit_cand[col_pref]
                registrar("rreo_resultado_orcamentario", "RREO · Resultado Orçamentário (Superávit/Déficit)", v, "BRL", an, col_pref, "Superavit", org, rreo_per, link_rreo)
                break
            if col_pref in deficit_cand:
                v, an, org = deficit_cand[col_pref]
                registrar("rreo_resultado_orcamentario", "RREO · Resultado Orçamentário (Superávit/Déficit)", -abs(v), "BRL", an, col_pref, "Deficit", org, rreo_per, link_rreo)
                break

        if d.get("encerrado") and not {"rcl", "dtp", "loa_dotacao_inicial", "rreo_despesa_empenhada"} <= achados.keys():
            raise ValueError(f"Demonstrativos RGF/RREO encerrados incompletos para {self.ibge}/{escopo}")

        return [(f"{escopo}-{k}", v) for k, v in sorted(achados.items())]


# ---------------------------------------------------------------- PNCP Atas e Termos Aditivos

class PNCPAtas:
    id = "pncp_atas"
    nome = "Atas de Registro de Preços (PNCP)"
    descricao = "Atas de registro de preços publicadas pela Prefeitura no PNCP, com vigência e processo de origem."
    publicador = "Portal Nacional de Contratações Públicas (PNCP)"
    periodicidade = "diária"

    def escopos_padrao(self, hoje, desde=None):
        if desde:
            return [str(a) for a in range(max(desde, 2021), hoje.year + 1)]
        # Uma ata vale até um ano (prorrogável): as publicadas no ano anterior seguem em uso e ainda recebem
        # correções e cancelamentos. Sem elas o alerta "empenho depois do fim da ata" fica sem base.
        return [str(hoje.year - 1), str(hoje.year)]

    def baixar(self, escopo):
        hoje = dt.date.today().strftime("%Y%m%d")
        ini, fim = f"{escopo}0101", min(f"{escopo}1231", hoje)
        dados = paginar_pncp("atas", {"dataInicial": ini, "dataFinal": fim, "cnpj": CNPJ_PREFEITURA})
        return json.dumps(dados, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        itens = []
        for a in json.loads(bruto.decode("utf-8")):
            ctrl = a.get("numeroControlePNCPAta")
            if not ctrl:
                continue
            objeto = limpar_texto(a.get("objetoContratacao"))
            orgao = limpar_texto(a.get("nomeUnidadeOrgao")) or limpar_texto(a.get("nomeOrgao")) or "Prefeitura de Taquarituba"
            num = limpar_texto(a.get("numeroAtaRegistroPreco"))
            ano_ata = a.get("anoAta")
            d = {
                "data": data_iso(a.get("dataAssinatura") or a.get("dataPublicacaoPncp")),
                "valor": None,
                "orgao": orgao,
                "pessoa": None,
                "titulo": f"Ata {num}/{ano_ata} · {(objeto or '')[:150]}".strip(" ·"),
                "numero_ata": num,
                "ano_ata": ano_ata,
                "vigencia_inicio": data_iso(a.get("vigenciaInicio")),
                "vigencia_fim": data_iso(a.get("vigenciaFim")),
                "cancelado": bool(a.get("cancelado")),
                "publicado_pncp": a.get("dataPublicacaoPncp"),
                "controle_pncp": ctrl,
                "controle_compra": a.get("numeroControlePNCPCompra"),
                "objeto": objeto,
                "link": f"https://pncp.gov.br/app/atas/{CNPJ_PREFEITURA}/{ano_ata or escopo}",
            }
            itens.append((ctrl, d))
        return sem_repetidas(sorted(itens, key=lambda x: x[0]), "ata")


class PNCPAditivos:
    id = "pncp_aditivos"
    nome = "Termos aditivos de contratos (PNCP)"
    descricao = "Termos aditivos e apostilamentos dos contratos da Prefeitura no PNCP, com acréscimos de valor e prazo."
    publicador = "Portal Nacional de Contratações Públicas (PNCP)"
    periodicidade = "diária"

    def escopos_padrao(self, hoje, desde=None):
        if desde:
            return [str(a) for a in range(max(desde, 2021), hoje.year + 1)]
        return [str(hoje.year - 1), str(hoje.year)] if hoje.month <= 2 else [str(hoje.year)]

    @staticmethod
    def _termos_contrato(c):
        a, s = c.get("anoContrato"), c.get("sequencialContrato")
        if not a or not s:
            return []
        url = f"{PNCP_API}/pncp/v1/orgaos/{CNPJ_PREFEITURA}/contratos/{a}/{s}/termos"
        b = baixar_url(url, tentativas=4, timeout=60)
        if not b:
            return []
        lista = json.loads(b.decode("utf-8"))
        if not isinstance(lista, list):
            raise ValueError(f"PNCP: termos do contrato {a}/{s} em formato inesperado")
        for x in lista:
            x["_contrato"] = c.get("numeroControlePNCP")
            x["_numero_contrato"] = c.get("numeroContratoEmpenho")
            x["_fornecedor"] = c.get("nomeRazaoSocialFornecedor")
            x["_fornecedor_tipo"] = c.get("tipoPessoa")
            x["_fornecedor_doc"] = c.get("niFornecedor")
            x["_valor_inicial_contrato"] = c.get("valorInicial")
            x["_ano_contrato"] = a
            x["_seq_contrato"] = s
            x["_orgao"] = (c.get("unidadeOrgao") or {}).get("nomeUnidade") or (c.get("orgaoEntidade") or {}).get("razaoSocial")
        return lista

    def baixar(self, escopo):
        hoje = dt.date.today().strftime("%Y%m%d")
        ini, fim = f"{escopo}0101", min(f"{escopo}1231", hoje)
        contratos = paginar_pncp("contratos", {"dataInicial": ini, "dataFinal": fim, "cnpjOrgao": CNPJ_PREFEITURA})
        termos = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for res in pool.map(self._termos_contrato, contratos):
                termos.extend(res)
        return json.dumps(termos, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        itens = []
        for t in json.loads(bruto.decode("utf-8")):
            ctrl = t.get("_contrato")
            seq_t = t.get("sequencialTermoContrato")
            if not ctrl or seq_t is None:
                continue
            pf = t.get("_fornecedor_tipo") == "PF"
            doc = mascarar_cpf(t.get("_fornecedor_doc")) if pf else formatar_cnpj(t.get("_fornecedor_doc"))
            fornecedor = limpar_texto(t.get("_fornecedor"))
            tipo = limpar_texto(t.get("tipoTermoContratoNome")) or "Termo"
            num_t = limpar_texto(t.get("numeroTermoContrato")) or str(seq_t)
            val_acr = t.get("valorAcrescido")
            if not isinstance(val_acr, (int, float)):
                val_acr = None
            objeto = limpar_texto(t.get("objetoTermoContrato"))
            d = {
                "data": data_iso(t.get("dataAssinatura") or t.get("dataPublicacaoPncp")),
                "valor": val_acr,
                "orgao": limpar_texto(t.get("_orgao")) or "Prefeitura de Taquarituba",
                "pessoa": fornecedor,
                "titulo": f"{tipo} {num_t} (contrato {t.get('_numero_contrato')}) · {fornecedor or 'sem fornecedor'}",
                "controle_contrato": ctrl,
                "numero_contrato": limpar_texto(t.get("_numero_contrato")),
                "sequencial_termo": seq_t,
                "numero_termo": num_t,
                "tipo_termo": tipo,
                "fornecedor_tipo": t.get("_fornecedor_tipo"),
                "fornecedor_documento": doc,
                "valor_acrescido": val_acr,
                "valor_global": t.get("valorGlobal"),
                "valor_inicial_contrato": t.get("_valor_inicial_contrato"),
                "prazo_aditado_dias": t.get("prazoAditadoDias"),
                "vigencia_fim": data_iso(t.get("dataVigenciaFim")),
                "objeto": objeto,
                "link": f"https://pncp.gov.br/app/contratos/{CNPJ_PREFEITURA}/{t.get('_ano_contrato')}/{t.get('_seq_contrato')}",
            }
            itens.append((f"{ctrl}#T{seq_t}", d))
        return sem_repetidas(sorted(itens, key=lambda x: x[0]), "termo aditivo")


# ---------------------------------------------------------------- Portais Municipais (Dados Abertos)

_RX_PROCESSO = re.compile(
    r"PROC(?:ESSO)?(?:\s+ADM(?:\.|INISTRATIVO)?)?(?:\s+LICITAT[ÓO]RIO)?\s*N[º°o.]?\s*(\d{1,5}/\d{4})",
    re.I,
)
_RX_MODALIDADE = re.compile(
    r"((?:PREG[ÃA]O|CONCORR[ÊE]NCIA|DISPENSA|INEXIGIBILIDADE|CHAMAMENTO\s+P[ÚU]BLICO)"
    r"(?:\s+(?:ELETR[ÔO]NIC[OA]|PRESENCIAL|P[ÚU]BLIC[OA]))?\s*N[º°o.]?\s*\d{1,5}/\d{4})",
    re.I,
)
_RX_CONTRATO = re.compile(r"CONTRATO\s*N[º°o.]?\s*(\d{1,5}/\d{2,4})", re.I)
_RX_ATO = re.compile(r"((?:LEI(?:\s+COMPLEMENTAR)?|DECRETO|PORTARIA)\s*N[º°o.]?\s*[\d.]+/\d{4})", re.I)


class _DadosAbertosSP:
    base_url = "https://www.taquarituba.sp.gov.br"
    modulo = ""
    ano_minimo = 2020
    periodicidade = "diária"

    def escopos_padrao(self, hoje, desde=None):
        ini = max(self.ano_minimo, desde or (hoje.year - 1 if hoje.month <= 2 else hoje.year))
        return [str(a) for a in range(ini, hoje.year + 1)]

    def baixar(self, escopo):
        dados, idx, total = [], 0, None
        for _ in range(50):
            url = f"{self.base_url}/api/dados-abertos/dados"
            params = {"modulo": self.modulo, "ano": escopo}
            if idx:
                params["$start_index"] = idx
            b = baixar_url(url, params)
            if not b:
                raise ValueError(f"{self.modulo}: resposta vazia em {escopo}, índice {idx}")
            j = json.loads(b.decode("utf-8"))
            if not isinstance(j, dict) or not isinstance(j.get("dados"), list):
                raise ValueError(f"{self.modulo}: resposta sem lista de dados")
            lote = j["dados"]
            if int(j.get("start_index", idx)) != idx or int(j.get("retornados", len(lote))) != len(lote):
                raise ValueError(f"{self.modulo}: página inconsistente no índice {idx}")
            if j.get("total") is not None:
                if total is not None and int(j["total"]) != total:
                    raise ValueError(f"{self.modulo}: total mudou durante a consulta")
                total = int(j["total"])
            dados.extend(lote)
            prox = j.get("proximo")
            if prox is None:
                if total is not None and total != len(dados):
                    raise ValueError(f"{self.modulo}: total anunciado difere dos registros recebidos")
                break
            # Use apenas o índice, mantendo o host e o módulo configurados.
            if isinstance(prox, str) and not prox.isdecimal():
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(prox).query)
                prox = (query.get("$start_index") or query.get("start_index") or ["-1"])[0]
            if not lote or int(prox) != len(dados):
                raise ValueError(f"{self.modulo}: paginação interrompida em {idx}")
            idx = len(dados)
        else:
            raise ValueError(f"{self.modulo}: mais de 50 páginas, coleta incompleta")
        return json.dumps(dados, ensure_ascii=False).encode("utf-8")


class DiarioOficial(_DadosAbertosSP):
    id = "prefeitura_diario"
    nome = "Diário Oficial Eletrônico de Taquarituba"
    descricao = "Matérias e edições do Diário Oficial Municipal, com extração de referências a processos, contratos e atos."
    publicador = "Prefeitura de Taquarituba"
    modulo = "diario-oficial-eletronico"
    ano_minimo = 2020

    def limpar(self, escopo, bruto):
        itens = []
        for ed in json.loads(bruto.decode("utf-8")):
            num_ed = ed.get("edicao") or ed.get("id")
            data = data_plausivel(ed.get("data"))
            url_ed = ed.get("url_download") or ed.get("url_leitura")
            materias = ed.get("materias") or []
            if not materias:
                d = {
                    "data": data, "valor": None, "orgao": self.publicador, "pessoa": None,
                    "titulo": f"Edição {num_ed} ({limpar_texto(ed.get('tipo_edicao')) or 'Diário Oficial'})",
                    "edicao": num_ed, "tipo_edicao": limpar_texto(ed.get("tipo_edicao")),
                    "paginas": ed.get("paginas"), "link": url_ed,
                }
                itens.append((f"ed-{num_ed}", d))
                continue
            for m in materias:
                mid = m.get("id")
                texto_bruto = limpar_texto(m.get("descricao")) or ""
                cat = limpar_texto(m.get("categoria"))
                sub = limpar_texto(m.get("subcategoria"))
                ent = limpar_texto(m.get("entidade")) or self.publicador
                resumo = texto_bruto[:140]
                proc = _RX_PROCESSO.search(texto_bruto)
                mod = _RX_MODALIDADE.search(texto_bruto)
                ct = _RX_CONTRATO.search(texto_bruto)
                ato = _RX_ATO.search(texto_bruto)
                d = {
                    "data": data, "valor": None, "orgao": ent, "pessoa": None,
                    "titulo": f"Ed. {num_ed} · {cat or 'Diário'} · {sub or ''} · {resumo}".replace(" ·  · ", " · "),
                    "edicao": num_ed,
                    "tipo_edicao": limpar_texto(ed.get("tipo_edicao")),
                    "categoria": cat,
                    "subcategoria": sub,
                    "codigo_materia": limpar_texto(m.get("codigo")),
                    "processo_ref": proc.group(1) if proc else None,
                    "modalidade_ref": limpar_texto(mod.group(1)) if mod else None,
                    "contrato_ref": ct.group(1) if ct else None,
                    "ato_ref": limpar_texto(ato.group(1)) if ato else None,
                    "texto": texto_bruto[:4000] or None,
                    "url_edicao": url_ed,
                    "link": m.get("url_download") or url_ed,
                }
                itens.append((f"ed-{num_ed}-mat-{mid}", d))
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


class DiarioOficialItai(DiarioOficial):
    id = "itai_diario"
    nome = "Diário Oficial Eletrônico de Itaí"
    descricao = "Edições e matérias publicadas no Diário Oficial de Itaí/SP."
    publicador = "Prefeitura de Itaí"
    base_url = "https://www.itai.sp.gov.br"
    ano_minimo = 2019

    def limpar(self, escopo, bruto):
        itens = super().limpar(escopo, bruto)
        for _, d in itens:
            d["municipio_ibge"] = "3521804"
            d["municipio"] = "Itaí"
        return itens


class LicitacoesMunicipais(_DadosAbertosSP):
    id = "prefeitura_licitacoes"
    nome = "Licitações no portal da Prefeitura"
    descricao = "Editais e processos licitatórios publicados diretamente no portal de dados abertos da Prefeitura."
    publicador = "Prefeitura de Taquarituba"
    modulo = "licitacao"
    ano_minimo = 2018

    def limpar(self, escopo, bruto):
        itens = []
        for r in json.loads(bruto.decode("utf-8")):
            lid = r.get("id")
            ano_r = r.get("ano") or escopo
            num = r.get("numero")
            proc = r.get("processo")
            cat = limpar_texto(r.get("categoria"))
            obj = limpar_texto(r.get("objeto") or r.get("resumo"))
            datas = (r.get("data_abertura"), r.get("data_cadastro"), r.get("data_acolhimento"))
            data = data_plausivel(*datas)
            d = {
                "data": data,
                "valor": None,
                "orgao": self.publicador,
                "pessoa": None,
                "titulo": f"{cat or 'Licitação'} {num}/{ano_r} (Proc. {proc}/{ano_r}) · {(obj or '')[:140]}",
                "modalidade": cat,
                "numero": f"{num}/{ano_r}" if num is not None else None,
                "processo": f"{proc}/{ano_r}" if proc is not None else None,
                "ano": ano_r,
                "status": limpar_texto(r.get("status")),
                "data_disputa": data_iso(r.get("data_disputa")),
                "objeto": obj,
                "link": f"{self.base_url}/licitacao",
            }
            if recusada := data_recusada(data, *datas):
                d["data_invalida_na_origem"] = recusada
            itens.append((f"lic-{lid}", d))
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


class LegislacaoMunicipal(_DadosAbertosSP):
    id = "prefeitura_legislacao"
    nome = "Leis, decretos e portarias municipais"
    descricao = "Catálogo de leis, decretos e demais atos normativos publicados no portal da Prefeitura."
    publicador = "Prefeitura de Taquarituba"
    modulo = "legislacao"
    ano_minimo = 2020

    def limpar(self, escopo, bruto):
        itens = []
        for r in json.loads(bruto.decode("utf-8")):
            lid = r.get("id")
            cat = limpar_texto(r.get("categoria"))
            num = r.get("numero")
            ano_r = r.get("ano") or escopo
            ementa = limpar_texto(r.get("descricao"))
            data = data_plausivel(r.get("data"))
            d = {
                "data": data,
                "valor": None,
                "orgao": self.publicador,
                "pessoa": None,
                "titulo": f"{cat or 'Ato'} {num}/{ano_r} · {(ementa or '')[:140]}",
                "categoria": cat,
                "situacao": limpar_texto(r.get("situacao")),
                "numero": num,
                "ano": ano_r,
                "legislatura": limpar_texto(r.get("legislatura")),
                "ementa": ementa,
                "link": f"{self.base_url}/legislacao/detalhe/{lid}/x",
            }
            if recusada := data_recusada(data, r.get("data")):
                d["data_invalida_na_origem"] = recusada
            itens.append((f"leg-{lid}", d))
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


# ---------------------------------------------------------------- CNES (Ministério da Saúde)

TIPOS_CNES = {
    "2": "Unidade Básica de Saúde / Centro de Saúde",
    "5": "Hospital Geral",
    "7": "Hospital Especializado",
    "22": "Consultório Isolado",
    "36": "Clínica / Centro de Especialidade",
    "39": "Unidade de Apoio Diagnose e Terapia",
    "43": "Farmácia",
    "50": "Unidade de Vigilância em Saúde",
    "70": "CAPS",
    "73": "Pronto Atendimento",
    "80": "Laboratório de Saúde Pública",
}


class CNESEstabelecimentos:
    ibge = "3553807"
    municipio = "Taquarituba"
    detalhar = True
    id = "sus_cnes"
    nome = "Estabelecimentos de saúde no CNES"
    descricao = "Cadastro Nacional de Estabelecimentos de Saúde (SUS e privados), com unidades básicas, hospitais e CAPS."
    publicador = "Ministério da Saúde · CNES"
    periodicidade = "Mensal"

    def escopos_padrao(self, hoje, desde=None):
        return ["atual"]

    def url(self, offset=0):
        return (f"https://apidadosabertos.saude.gov.br/cnes/estabelecimentos"
                f"?codigo_municipio={self.ibge[:6]}&limit=20&offset={offset}")

    def baixar(self, escopo):
        todos, offset = [], 0
        while True:
            b = baixar_url(self.url(offset), timeout=40)
            if not b:
                break
            j = json.loads(b.decode("utf-8"))
            lote = j.get("estabelecimentos") or []
            todos.extend(lote)
            if len(lote) < 20:
                break
            offset += 20
        return json.dumps({
            "ibge": self.ibge, "municipio": self.municipio,
            "ano": dt.date.today().year, "estabelecimentos": todos,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        d = json.loads(bruto.decode("utf-8"))
        est = d.get("estabelecimentos") or []
        if not est or str(d.get("ibge")) != self.ibge:
            raise ValueError("CNES vazio ou município divergente")
        ano = int(d["ano"])
        cod6 = self.ibge[:6]
        sus_cnt = ubs_cnt = hosp_cnt = caps_cnt = pa_cnt = 0
        itens = []
        link = f"https://cnes.datasus.gov.br/pages/estabelecimentos/consulta.jsp"
        for e in est:
            if str(e.get("codigo_municipio")) != cod6:
                raise ValueError("Estabelecimento CNES de outro município")
            tipo = str(e.get("codigo_tipo_unidade") or "")
            esfera = str(e.get("codigo_esfera_administrativa_unidade") or "")
            atende_sus = (str(e.get("estabelecimento_faz_atendimento_ambulatorial_sus") or "").upper() in ("SIM", "S", "1")
                          or esfera in ("1", "2", "3")
                          or str(e.get("estabelecimento_possui_atendimento_hospitalar") or "") == "1" and tipo in ("5", "7"))
            if atende_sus:
                sus_cnt += 1
            if tipo == "2":
                ubs_cnt += 1
            elif tipo in ("5", "7"):
                hosp_cnt += 1
            elif tipo == "70":
                caps_cnt += 1
            elif tipo == "73":
                pa_cnt += 1

            if self.detalhar and atende_sus:
                cnes = e.get("codigo_cnes")
                nome_f = limpar_texto(e.get("nome_fantasia") or e.get("nome_razao_social"))
                itens.append((f"cnes-{cnes}", {
                    "data": f"{ano}-01-01", "ano": ano, "indicador": f"cnes_{cnes}",
                    "conta": TIPOS_CNES.get(tipo, f"Tipo {tipo}"),
                    "medida": 1, "unidade": "estabelecimento",
                    "valor": None, "orgao": nome_f, "pessoa": None,
                    "codigo_cnes": cnes, "tipo_unidade": tipo,
                    "tipo_descricao": TIPOS_CNES.get(tipo, f"Tipo {tipo}"),
                    "endereco": limpar_texto(e.get("endereco_estabelecimento")),
                    "bairro": limpar_texto(e.get("bairro_estabelecimento")),
                    "turno": limpar_texto(e.get("descricao_turno_atendimento")),
                    "atendimento_sus": True,
                    "latitude": e.get("latitude_estabelecimento_decimo_grau"),
                    "longitude": e.get("longitude_estabelecimento_decimo_grau"),
                    "titulo": f"CNES {cnes} · {nome_f} ({TIPOS_CNES.get(tipo, 'Tipo ' + tipo)})",
                    "link": link,
                }))

        agregados = [
            ("cnes_total", "Total de estabelecimentos no CNES", len(est)),
            ("cnes_sus", "Estabelecimentos com atendimento SUS no CNES", sus_cnt),
            ("cnes_ubs", "Unidades Básicas de Saúde (UBS) no CNES", ubs_cnt),
            ("cnes_hospital", "Hospitais no CNES", hosp_cnt),
            ("cnes_caps", "Centros de Atenção Psicossocial (CAPS) no CNES", caps_cnt),
            ("cnes_pronto_atendimento", "Prontos Atendimentos no CNES", pa_cnt),
        ]
        for cod, nome, val in agregados:
            itens.append((f"{ano}-{cod}", {
                "data": f"{ano}-01-01", "ano": ano, "indicador": cod, "conta": nome,
                "medida": val, "unidade": "estabelecimentos", "valor": None,
                "orgao": self.publicador, "pessoa": None,
                "titulo": f"{ano} · {nome} · {val}", "link": self.url(0),
            }))
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- Emendas Federais (CGU)

CIDADES_CGU = {"TAQUARITUBA": "3553807", "ITAI": "3521804", "FARTURA": "3515400", "TAGUAI": "3553005"}


class EmendasFederais:
    ibge = "3553807"
    municipio = "Taquarituba"
    detalhar = True
    id = "cgu_emendas"
    nome = "Emendas parlamentares federais pagas"
    descricao = "Pagamentos de emendas parlamentares federais a favorecidos sediados no município (CGU)."
    publicador = "Controladoria-Geral da União · Portal da Transparência"
    periodicidade = "Mensal (arquivo consolidado)"
    url_zip = "https://portaldatransparencia.gov.br/download-de-dados/emendas-parlamentares/UNICO"

    def escopos_padrao(self, hoje, desde=None):
        return ["historico"]

    def baixar(self, escopo):
        b = _baixar_zip_cache(self.url_zip, accept="*/*", timeout=180)
        sha = hashlib.sha256(b).hexdigest()
        meta_emendas, favorecidos = {}, []
        with zipfile.ZipFile(io.BytesIO(b)) as zf:
            nomes = {n.lower(): n for n in zf.namelist()}
            if "emendasparlamentares.csv" in nomes:
                with zf.open(nomes["emendasparlamentares.csv"]) as f:
                    reader = csv.DictReader(io.TextIOWrapper(f, encoding="latin-1", errors="replace"), delimiter=";")
                    for r in reader:
                        cod = (r.get("Código da Emenda") or "").strip()
                        if cod and cod not in meta_emendas:
                            meta_emendas[cod] = {
                                "ano_emenda": (r.get("Ano da Emenda") or "").strip(),
                                "funcao": limpar_texto(r.get("Nome Função")),
                                "subfuncao": limpar_texto(r.get("Nome Subfunção")),
                                "acao": limpar_texto(r.get("Nome Ação")),
                            }
            if "emendasparlamentares_porfavorecido.csv" not in nomes:
                raise ValueError("Arquivo EmendasParlamentares_PorFavorecido.csv ausente no ZIP da CGU")
            with zf.open(nomes["emendasparlamentares_porfavorecido.csv"]) as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="latin-1", errors="replace"), delimiter=";")
                cods_usados = set()
                for r in reader:
                    if (r.get("UF Favorecido") or "").strip().upper() != "SP":
                        continue
                    mun = sem_acento(r.get("Município Favorecido") or "").upper()
                    if mun in CIDADES_CGU:
                        favorecidos.append(r)
                        cod = (r.get("Código da Emenda") or "").strip()
                        if cod:
                            cods_usados.add(cod)
        meta_filtrada = {k: meta_emendas[k] for k in cods_usados if k in meta_emendas}
        return json.dumps({
            "sha256_zip": sha,
            "por_favorecido": favorecidos,
            "meta_emendas": meta_filtrada,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        j = json.loads(bruto.decode("utf-8"))
        meta = j.get("meta_emendas") or {}
        alvo_mun = sem_acento(self.municipio).upper()
        itens = []
        totais_ano = defaultdict(lambda: [0.0, 0])
        for r in j.get("por_favorecido") or []:
            if (r.get("UF Favorecido") or "").strip().upper() != "SP":
                continue
            mun = sem_acento(r.get("Município Favorecido") or "").upper()
            if mun != alvo_mun:
                continue
            ym = re.sub(r"\D", "", r.get("Ano/Mês") or "")
            if len(ym) != 6:
                continue
            ano_pg = int(ym[:4])
            mes_pg = ym[4:]
            valor = valor_br(r.get("Valor Recebido"))
            if not self.detalhar:
                if valor is not None:
                    totais_ano[ano_pg][0] += valor
                    totais_ano[ano_pg][1] += 1
                continue
            autor = limpar_texto(r.get("Nome do Autor da Emenda"))
            fav = limpar_texto(r.get("Favorecido"))
            cod = limpar_texto(r.get("Código da Emenda")) or "S/I"
            tipo = limpar_texto(r.get("Tipo de Emenda"))
            doc_raw = re.sub(r"\D", "", r.get("Código do Favorecido") or "")
            doc = formatar_cnpj(doc_raw) if len(doc_raw) == 14 else mascarar_cpf(doc_raw)
            info = meta.get(cod, {})
            d = {
                "data": f"{ano_pg}-{mes_pg}-01",
                "ano": ano_pg,
                "competencia": f"{ano_pg}-{mes_pg}",
                "valor": valor,
                "orgao": fav,
                "pessoa": autor,
                "titulo": f"Emenda {cod} ({autor or 'Sem info'}) → {fav or 'Favorecido'}",
                "codigo_emenda": cod,
                "ano_emenda": info.get("ano_emenda"),
                "tipo_emenda": tipo,
                "funcao": info.get("funcao"),
                "subfuncao": info.get("subfuncao"),
                "acao": info.get("acao"),
                "favorecido_documento": doc,
                "natureza_juridica": limpar_texto(r.get("Natureza Jurídica")),
                "municipio_ibge": self.ibge,
                "link": "https://portaldatransparencia.gov.br/emendas",
            }
            chave = f"{ym}|{cod}|{doc_raw}|{autor or ''}|{valor}"
            itens.append((chave, d))
        if not self.detalhar:
            for ano_pg, (tot, n) in sorted(totais_ano.items()):
                itens.append((f"{ano_pg}-emendas_pagas", {
                    "data": f"{ano_pg}-12-31",
                    "ano": ano_pg,
                    "indicador": "emendas_pagas",
                    "conta": "Emendas parlamentares federais pagas (CGU)",
                    "medida": round(tot, 2),
                    "unidade": "BRL",
                    "valor": None,
                    "orgao": self.publicador,
                    "pessoa": None,
                    "lancamentos": n,
                    "municipio_ibge": self.ibge,
                    "titulo": f"{ano_pg} · Emendas federais pagas · R$ {tot:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
                    "link": "https://portaldatransparencia.gov.br/emendas",
                }))
            return itens
        if not itens:
            raise ValueError(f"Nenhuma emenda federal encontrada para {self.municipio}")
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


# ---------------------------------------------------------------- IBGE Domicílios (Água e Lixo Censo 2022)

class IBGEDomicilios:
    ibge = "3553807"
    municipio = "Taquarituba"
    id = "ibge_domicilios"
    nome = "Abastecimento de água e coleta de lixo (Censo)"
    descricao = "Domicílios particulares permanentes ocupados por acesso à rede de água e destino do lixo."
    publicador = "IBGE · Censo Demográfico"
    periodicidade = "Censitária"
    tabelas = {
        "agua": (6803, "1821", ("72129", "72144"), "Abastecimento de água"),
        "lixo": (6892, "67", ("10972", "2520"), "Destino do lixo"),
    }

    def escopos_padrao(self, hoje, desde=None):
        return list(self.tabelas)

    def url(self, escopo):
        tabela, cls_id, *_ = self.tabelas[escopo]
        return (f"https://servicodados.ibge.gov.br/api/v3/agregados/{tabela}/periodos/all/"
                f"variaveis/381?localidades=N6[{self.ibge}]&classificacao={cls_id}[all]")

    def baixar(self, escopo):
        return baixar_url(self.url(escopo))

    def limpar(self, escopo, bruto):
        _, cls_id, obrigatorios, tema = self.tabelas[escopo]
        campo, = json.loads(bruto)
        if campo["id"] != "381" or campo["unidade"] != "Unidades":
            raise ValueError(f"Variável inválida em {escopo}")
        itens = {}
        for r in campo["resultados"]:
            classe, = [c for c in r["classificacoes"] if c["id"] == cls_id]
            (codigo, nome), = classe["categoria"].items()
            local, = r["series"]
            if local["localidade"]["id"] != self.ibge:
                raise ValueError("Localidade inválida")
            for ano, n in local["serie"].items():
                if n in ("-", "...", "X", None):
                    continue
                if not str(n).isdecimal() or not re.fullmatch(r"[0-9]{4}", ano):
                    raise ValueError("Série censitária inválida")
                ind = f"{escopo}_{codigo}"
                chave = f"{ano}-{ind}"
                itens[chave] = {
                    "data": f"{ano}-01-01", "ano": int(ano), "indicador": ind,
                    "medida": int(n), "unidade": "domicilios", "valor": None,
                    "orgao": "IBGE", "pessoa": None, "conta": f"{tema} · {nome}",
                    "titulo": f"{ano} · {tema} · {nome} · {n} domicílios",
                    "link": self.url(escopo),
                }
        anos_enc = {k[:4] for k in itens}
        if not itens or any(f"{a}-{escopo}_{c}" not in itens for a in anos_enc for c in obrigatorios):
            raise ValueError(f"Censo {escopo} incompleto")
        return sorted(itens.items())


# ---------------------------------------------------------------- SINISA Água e Resíduos

def _ler_xlsx_zip(zip_bytes, filtro_nome):
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        cands = [n for n in zf.namelist() if filtro_nome(n) and n.endswith(".xlsx")]
        if not cands:
            raise ValueError("Planilha esperada ausente no ZIP do SINISA")
        planilha = io.BytesIO(zf.read(cands[0]))
    with zipfile.ZipFile(planilha) as x:
        textos = ["".join(n.itertext()) for n in ET.fromstring(x.read("xl/sharedStrings.xml"))]
        with x.open("xl/worksheets/sheet1.xml") as xml:
            for _, row in ET.iterparse(xml):
                if row.tag.endswith("}row"):
                    d = {}
                    for c in row.findall("{*}c"):
                        v = c.findtext("{*}v")
                        if v is not None:
                            col = c.attrib["r"].rstrip("0123456789")
                            d[col] = textos[int(v)] if c.get("t") == "s" else v
                    yield d
                    row.clear()


class _SinisaModulo:
    ibge = "3553807"
    municipio = "Taquarituba"
    publicador = "Ministério das Cidades · SINISA"
    periodicidade = "Anual"
    base = "https://www.gov.br/cidades/pt-br/acesso-a-informacao/acoes-e-programas/saneamento/sinisa/resultados-sinisa"

    def escopos_padrao(self, hoje, desde=None):
        anos = ["2024"]
        for edicao in range(2026, hoje.year + 1):
            try:
                self.url(str(edicao - 1))
                anos.append(str(edicao - 1))
            except Exception:
                pass
        return anos


class SinisaAgua(_SinisaModulo):
    id = "sinisa_agua"
    nome = "Abastecimento de água, perdas e despesas (SINISA)"
    descricao = "Cobertura de rede de água, perdas na distribuição, consumo e despesa do prestador."
    campos = {
        "IAG0001": "Percentual",
        "IAG0002": "Percentual",
        "IAG2013": "Percentual",
        "IAG2009": "m³/economia/mês",
        "IFA2002": "R$/m³",
        "IFA2005": "R$/economia.ano",
    }

    def url(self, escopo):
        pagina = f"{self.base}/resultados-sinisa-{int(escopo) + 1}"
        html_p = baixar_url(pagina, accept="*/*", timeout=60).decode("utf-8", "ignore")
        links = re.findall(r'href="([^"]+)"', html_p)
        cands = sorted({l for l in links if l.startswith("https://www.gov.br/")
                        and l.lower().endswith(".zip")
                        and ("resultados_ref" in l.lower() or ("agua" in l.lower() and "aguaspluviais" not in l.lower()))})
        if not cands:
            raise ValueError("ZIP de água do SINISA não localizado")
        return cands[0]

    def baixar(self, escopo):
        url = self.url(escopo)
        b = _baixar_zip_cache(url, accept="*/*", timeout=180)
        rows = _ler_xlsx_zip(b, lambda n: "Indicadores_Base Municipal" in n)
        cab = [next(rows) for _ in range(12)]
        if "Ano de referência " + escopo not in cab[4].values():
            raise ValueError("Ano do SINISA Água divergente")
        mun, = [r for r in rows if r.get("A") == self.ibge]
        return json.dumps({
            "url": url, "sha256_zip": hashlib.sha256(b).hexdigest(),
            "titulos": cab[9], "unidades": cab[10], "codigos": cab[11], "municipio": mun,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        d = json.loads(bruto.decode("utf-8"))
        r = d["municipio"]
        if r.get("A") != self.ibge:
            raise ValueError("Município divergente no SINISA Água")
        itens = []
        for codigo, unidade in self.campos.items():
            col, = [k for k, v in d["codigos"].items() if v == codigo]
            if d["unidades"].get(col) != unidade:
                raise ValueError(f"Unidade inesperada em {codigo}")
            raw_v = r.get(col)
            if raw_v in (None, "", "null"):
                continue
            try:
                val = round(float(raw_v), 2)
            except ValueError:
                continue
            tit = limpar_texto(d["titulos"].get(col)) or codigo
            itens.append((f"{escopo}-12-31-{codigo}", {
                "data": f"{escopo}-12-31", "ano": int(escopo), "indicador": codigo,
                "conta": tit, "medida": val, "unidade": unidade, "valor": None,
                "pessoa": None, "orgao": self.publicador, "prestador": r.get("J"),
                "titulo": f"{escopo}-12 · {tit} · {val} {unidade}", "link": d["url"],
            }))
        return itens


class SinisaResiduos(_SinisaModulo):
    id = "sinisa_residuos"
    nome = "Coleta de resíduos sólidos e coleta seletiva (SINISA)"
    descricao = "Cobertura de coleta domiciliar, coleta seletiva, destinação e despesas de manejo de resíduos."
    campos = {
        "IRS0001": "Percentual",
        "IRS0005": "Percentual",
        "IRS1004": "Kg/hab.dia",
        "IRS3001": "Percentual",
        "IRS3002": "Percentual",
        "IFR2002": "R$/habitante.ano",
        "IFR2003": "R$/habitante.ano",
    }

    def url(self, escopo):
        pagina = f"{self.base}/resultados-sinisa-{int(escopo) + 1}"
        html_p = baixar_url(pagina, accept="*/*", timeout=60).decode("utf-8", "ignore")
        links = re.findall(r'href="([^"]+)"', html_p)
        cands = sorted({l for l in links if l.startswith("https://www.gov.br/")
                        and "residuo" in l.lower() and l.lower().endswith(".zip")})
        if not cands:
            raise ValueError("ZIP de resíduos do SINISA não localizado")
        return cands[0]

    def baixar(self, escopo):
        url = self.url(escopo)
        b = _baixar_zip_cache(url, accept="*/*", timeout=180)
        rows = _ler_xlsx_zip(b, lambda n: "RESIDUOS_Indicadores" in n)
        cab = [next(rows) for _ in range(13)]
        if not any(escopo in str(v) for r in cab[:5] for v in r.values()):
            raise ValueError("Ano do SINISA Resíduos divergente")
        mun, = [r for r in rows if r.get("B") == self.ibge]
        return json.dumps({
            "url": url, "sha256_zip": hashlib.sha256(b).hexdigest(),
            "codigos": cab[10], "titulos": cab[11], "unidades": cab[12], "municipio": mun,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        d = json.loads(bruto.decode("utf-8"))
        r = d["municipio"]
        if r.get("B") != self.ibge:
            raise ValueError("Município divergente no SINISA Resíduos")
        itens = []
        for codigo, unidade in self.campos.items():
            col, = [k for k, v in d["codigos"].items() if v == codigo]
            if d["unidades"].get(col) != unidade:
                raise ValueError(f"Unidade inesperada em {codigo}")
            raw_v = r.get(col)
            if raw_v in (None, "", "null"):
                continue
            try:
                val = round(float(raw_v), 2)
            except ValueError:
                continue
            tit = limpar_texto(d["titulos"].get(col)) or codigo
            itens.append((f"{escopo}-12-31-{codigo}", {
                "data": f"{escopo}-12-31", "ano": int(escopo), "indicador": codigo,
                "conta": tit, "medida": val, "unidade": unidade, "valor": None,
                "pessoa": None, "orgao": self.publicador,
                "titulo": f"{escopo}-12 · {tit} · {val} {unidade}", "link": d["url"],
            }))
        return itens


# ---------------------------------------------------------------- FNDE PNAE (Alimentação Escolar)

_MESES_FNDE = {"JAN": 1, "FEV": 2, "MAR": 3, "ABR": 4, "MAI": 5, "JUN": 6,
               "JUL": 7, "AGO": 8, "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12}


def ordens_fnde(txt, celula=None):
    """Linhas de liberação (ordens bancárias) da consulta de liberações do FNDE.

    Toda linha com cara de liberação (5 colunas ou mais, primeira coluna dd/mmm/aaaa) precisa ser lida
    por inteiro: mês desconhecido, data impossível ou valor ilegível recusam o período todo, em vez de a
    linha sumir em silêncio e o total do ano ficar menor."""
    celula = celula or (lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip())
    ordens, recusadas = [], []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S | re.I):
        c = [celula(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)]
        if len(c) < 5 or not re.match(r"\s*\d{1,2}/[^/\s]{3}/\d{4}\s*$", c[0] or ""):
            continue
        d, m, y = c[0].strip().split("/")
        mes = _MESES_FNDE.get(m.upper())
        val = valor_br(c[2])
        try:
            data = dt.date(int(y), mes, int(d)).isoformat() if mes else None
        except ValueError:
            data = None
        if data is None or val is None:
            recusadas.append(f"{c[0]} / {c[2]}")
            continue
        ordens.append({"data": data, "ordem": limpar_texto(c[1]), "valor": val,
                       "parcela": limpar_texto(c[3]), "modalidade": limpar_texto(c[4]) or ""})
    if recusadas:
        raise ValueError(f"{len(recusadas)} de {len(recusadas) + len(ordens)} liberações do FNDE com data ou valor "
                         f"ilegível ({'; '.join(recusadas[:3])}); período não gravado para o total não ficar menor")
    return ordens


def _etapa_pnae(txt):
    t = txt.upper()
    for chave, nome in [("MAIS EDUCA", "Mais Educação"), ("CRECHE", "Creche"), ("PR", "Pré-escola"),
                        ("FUND", "Ensino fundamental"), ("MEDIO", "Ensino médio"), ("MÉDIO", "Ensino médio"),
                        ("EJA", "EJA"), ("AEE", "AEE")]:
        if chave == "PR" and "PRÉ" not in t and "PRE-" not in t and "PRE " not in t:
            continue
        if chave in t:
            return nome
    return limpar_texto(txt) or "Outros"


class FNDEPnae:
    ibge = "3553807"
    municipio = "Taquarituba"
    detalhar = True
    id = "fnde_pnae"
    nome = "Repasses do FNDE para alimentação escolar (PNAE)"
    descricao = "Ordens bancárias e total anual do Programa Nacional de Alimentação Escolar (PNAE) por etapa de ensino."
    publicador = "FNDE · Liberações SIGEF"
    periodicidade = "Mensal (parcelas anuais)"
    url_form = "https://www.fnde.gov.br/pls/simad/internet_fnde.liberacoes_result_pc"

    def escopos_padrao(self, hoje, desde=None):
        ini = max(2022, desde or hoje.year - 1)
        return [str(a) for a in range(ini, hoje.year + 1)]

    def baixar(self, escopo):
        dados = urllib.parse.urlencode({
            "p_ano": int(escopo), "p_verifica": "sigef", "p_programa": "C7",
            "p_cgc": "", "p_uf": "SP", "p_municipio": self.ibge[:6], "p_tp_entidade": "02",
        }).encode("latin-1")
        for i in range(4):
            try:
                req = urllib.request.Request(self.url_form, data=dados, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=90) as r:
                    return r.read()
            except OSError:
                if i == 3:
                    raise
                time.sleep(3 * (i + 1))

    def limpar(self, escopo, bruto):
        txt = bruto.decode("latin-1", errors="replace")
        ordens = []
        por_etapa = defaultdict(float)
        for o in ordens_fnde(txt):
            et = _etapa_pnae(o["modalidade"])
            por_etapa[et] += o["valor"]
            ordens.append({**o, "modalidade_fnde": o["modalidade"], "etapa": et})
        if not ordens:
            if int(escopo) >= dt.date.today().year:
                return []
            raise ValueError(f"Sem liberações PNAE para {self.municipio}/{escopo}")

        total = round(sum(o["valor"] for o in ordens), 2)
        itens = [(f"{escopo}-pnae_total", {
            "data": f"{escopo}-12-31",
            "ano": int(escopo),
            "indicador": "pnae_total",
            "conta": "Repasses FNDE · PNAE (Alimentação Escolar)",
            "medida": total,
            "unidade": "BRL",
            "valor": None,
            "orgao": f"Prefeitura de {self.municipio}",
            "pessoa": "FNDE · PNAE",
            "ordens": len(ordens),
            "por_etapa": {k: round(v, 2) for k, v in sorted(por_etapa.items())},
            "titulo": f"{escopo} · PNAE (Alimentação Escolar) · R$ {total:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
            "link": "https://www.fnde.gov.br/pls/simad/internet_fnde.LIBERACOES_01_PC",
        })]
        if self.detalhar:
            det = []
            for o in ordens:
                det.append((f"{escopo}-ob-{o['ordem']}-{o['parcela']}-{o['data']}", {
                    "data": o["data"],
                    "ano": int(escopo),
                    "valor": o["valor"],
                    "orgao": f"Prefeitura de {self.municipio}",
                    "pessoa": "FNDE · PNAE",
                    "etapa": o["etapa"],
                    "modalidade_fnde": o["modalidade_fnde"],
                    "parcela": o["parcela"],
                    "ordem_bancaria": o["ordem"],
                    "titulo": f"PNAE {o['etapa']} · parcela {o['parcela']} · OB {o['ordem']}",
                    "link": "https://www.fnde.gov.br/pls/simad/internet_fnde.LIBERACOES_01_PC",
                }))
            itens.extend(numerar_repetidas(sorted(det, key=lambda x: x[0])))
        return itens


# ---------------------------------------------------------------- Itaí Licitações e TCE-SP Regional

class LicitacoesItai(LicitacoesMunicipais):
    id = "itai_licitacoes"
    nome = "Licitações no portal de Itaí"
    descricao = "Editais e processos licitatórios publicados no portal de dados abertos de Itaí/SP."
    publicador = "Prefeitura de Itaí"
    base_url = "https://www.itai.sp.gov.br"
    ano_minimo = 2019

    def limpar(self, escopo, bruto):
        itens = super().limpar(escopo, bruto)
        for _, d in itens:
            d["municipio_ibge"] = "3521804"
            d["municipio"] = "Itaí"
        return itens


SLUGS_TCE = {"3521804": "itai", "3515400": "fartura", "3553005": "taguai"}


class TCEResumoRegional:
    ibge = "3521804"
    municipio = "Itaí"
    id = "tce_resumo"
    nome = "Resumo mensal TCE-SP (vizinhos)"
    descricao = "Totais mensais agregados de receitas, repasses (FPM, SUS, FNDE) e pagamentos (TCE-SP)."
    publicador = "Tribunal de Contas do Estado de São Paulo (TCE-SP)"
    periodicidade = "Mensal"

    def escopos_padrao(self, hoje, desde=None):
        ini = max(2025, desde or hoje.year)
        return [f"{a}-{m:02d}" for a in range(ini, hoje.year + 1)
                for m in range(1, 13) if (a, m) <= (hoje.year, hoje.month)]

    def baixar(self, escopo):
        slug = SLUGS_TCE[self.ibge]
        ano, mes = escopo.split("-")
        b_rec = baixar_url(f"https://transparencia.tce.sp.gov.br/api/json/receitas/{slug}/{ano}/{int(mes)}") or b"[]"
        b_des = baixar_url(f"https://transparencia.tce.sp.gov.br/api/json/despesas/{slug}/{ano}/{int(mes)}") or b"[]"
        recs = json.loads(b_rec.decode("utf-8"))
        desps = json.loads(b_des.decode("utf-8"))
        if not recs and not desps:
            return json.dumps({"vazio": True, "escopo": escopo, "ibge": self.ibge}).encode("utf-8")

        rec_liq = fpm_liq = sus_liq = fnde_liq = 0
        for r in recs:
            v = valor_br(r.get("vl_arrecadacao"))
            if v is None:
                continue
            ct = round(v * 100)
            rec_liq += ct
            cod = re.sub(r"\D", "", str(r.get("ds_alinea") or ""))[:8]
            if cod.startswith("171151"):
                fpm_liq += ct
            elif cod.startswith("1713"):
                sus_liq += ct
            elif cod.startswith("1714"):
                fnde_liq += ct

        pago_tot = 0
        forns = defaultdict(int)
        forns_nome = {}
        for d in desps:
            if limpar_texto(d.get("evento")) != "Valor Pago":
                continue
            v = valor_br(d.get("vl_despesa"))
            if v is None:
                continue
            ct = round(v * 100)
            pago_tot += ct
            ident = limpar_texto(d.get("id_fornecedor")) or limpar_texto(d.get("nm_fornecedor")) or "sem_id"
            forns[ident] += ct
            forns_nome[ident] = limpar_texto(d.get("nm_fornecedor")) or ident

        top5 = [{"fornecedor": forns_nome[k], "pago": round(v / 100, 2)}
                for k, v in sorted(forns.items(), key=lambda x: -x[1])[:5]]
        return json.dumps({
            "escopo": escopo,
            "ibge": self.ibge,
            "slug": slug,
            "sha256_receitas": hashlib.sha256(b_rec).hexdigest(),
            "sha256_despesas": hashlib.sha256(b_des).hexdigest(),
            "linhas_receitas": len(recs),
            "linhas_despesas": len(desps),
            "receita_liquida": round(rec_liq / 100, 2) if recs else None,
            "fpm_liquido": round(fpm_liq / 100, 2) if recs else None,
            "sus_liquido": round(sus_liq / 100, 2) if recs else None,
            "fnde_liquido": round(fnde_liq / 100, 2) if recs else None,
            "pago_total": round(pago_tot / 100, 2) if desps else None,
            "fornecedores_pagos": len(forns) if desps else None,
            "top_fornecedores": top5,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        j = json.loads(bruto.decode("utf-8"))
        if j.get("vazio"):
            return []
        if str(j.get("ibge")) != self.ibge or j.get("escopo") != escopo:
            raise ValueError("Escopo ou município divergente no TCE regional")
        slug = j["slug"]
        link = f"https://transparencia.tce.sp.gov.br/municipio/{slug}"
        ano = int(escopo[:4])
        specs = [
            ("tce_receita_liquida", "TCE · Receita líquida mensal", j.get("receita_liquida"), "BRL"),
            ("tce_pago", "TCE · Despesas pagas mensais", j.get("pago_total"), "BRL"),
            ("tce_fpm_liquido", "TCE · FPM líquido mensal", j.get("fpm_liquido"), "BRL"),
            ("tce_sus_liquido", "TCE · SUS União líquido mensal", j.get("sus_liquido"), "BRL"),
            ("tce_fnde_liquido", "TCE · FNDE líquido mensal", j.get("fnde_liquido"), "BRL"),
            ("tce_fornecedores_pagos", "TCE · Fornecedores distintos pagos no mês", j.get("fornecedores_pagos"), "fornecedores"),
        ]
        itens = []
        for ind, nome, val, unid in specs:
            if val is None:
                continue
            extra = {"top_fornecedores": j.get("top_fornecedores")} if ind == "tce_pago" else {}
            itens.append((f"{escopo}-{ind}", {
                "data": f"{escopo}-01", "ano": ano, "competencia": escopo,
                "indicador": ind, "conta": nome, "medida": val, "unidade": unid,
                "valor": None, "orgao": self.publicador, "pessoa": None,
                "titulo": f"{escopo} · {nome} · {val}", "link": link, **extra,
            }))
        return itens
