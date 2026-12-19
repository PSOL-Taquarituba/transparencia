"""Fontes exclusivas e ampliadas para Taquarituba (IBGE 3553807).

Inclui coletores de APIs públicas e scrapers HTML determinísticos (Câmara Municipal,
TCE-SP IEG-M), usando somente biblioteca padrão do Python 3.
"""
import datetime as dt
import html
import io
import json
import re
import time
import urllib.parse
import zipfile
from collections import defaultdict

from . import banco
from .novas_fontes import (
    PNCP_API,
    CNPJ_PREFEITURA,
    _DadosAbertosSP,
    ordens_fnde,
    sem_repetidas,
    _baixar_zip_cache,
    _ler_xlsx_zip,
    baixar_url,
    data_iso,
    data_plausivel,
    data_recusada,
    formatar_cnpj,
    limpar_texto,
    mascarar_cpf,
    numerar_repetidas,
    paginar_pncp,
)
from .servicos import Servidores, item

IBGE_TAQUARITUBA = "3553807"


def _sem_copias(itens):
    """Tira as cópias exatas (mesma chave e mesmo conteúdo) que a sobreposição de páginas da Câmara produz.
    Chave igual com conteúdo diferente continua numerada (#2), como antes: o portal não garante id em todo card."""
    vistos, saida = set(), []
    for chave, dados in itens:
        marca = (chave, json.dumps(dados, sort_keys=True, ensure_ascii=False))
        if marca not in vistos:
            vistos.add(marca)
            saida.append((chave, dados))
    return saida


def _limpar_html_celula(s):
    """Remove tags HTML e normaliza espaços."""
    s = re.sub(r"<[^>]+>", " ", s or "")
    return limpar_texto(html.unescape(s)) or ""


def _data_br_iso(s):
    """Converte DD/MM/AAAA (com ou sem hora) para AAAA-MM-DD."""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", s or "")
    if not m:
        return None
    d, mo, y = m.groups()
    return f"{y}-{mo}-{d}"


def _numero_ou_none(v):
    """Converte string numérica BR ou US para float/int, ignorando textos de erro."""
    if v in (None, "", "-", "...", "X", "null"):
        return None
    s = str(v).strip()
    if any(t in s.lower() for t in ("não calc", "nao calc", "div/0", "não inf", "nao inf")):
        return None
    try:
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        f = float(s)
        return int(f) if f.is_integer() and "." not in str(v) else round(f, 4)
    except ValueError:
        return None


# ---------------------------------------------------------------- Concursos da Prefeitura

class PrefeituraConcursos(_DadosAbertosSP):
    """Editais de concursos e processos seletivos da Prefeitura de Taquarituba."""

    id = "prefeitura_concursos"
    nome = "Concursos e processos seletivos de Taquarituba"
    descricao = "Editais de concursos públicos e processos seletivos publicados no portal de dados abertos."
    publicador = "Prefeitura de Taquarituba"
    modulo = "concurso"
    ano_minimo = 2014

    def limpar(self, escopo, bruto):
        itens = []
        for r in json.loads(bruto.decode("utf-8")):
            cid = r.get("id")
            if cid is None:
                continue
            ano = int(r.get("ano") or escopo)
            cat = limpar_texto(r.get("categoria")) or "Concurso"
            num = limpar_texto(str(r.get("numero") or ""))
            obj = limpar_texto(r.get("objeto"))
            resumo = limpar_texto(r.get("resumo"))
            datas = (r.get("data_abertura"), r.get("data_acolhimento"), r.get("data_cadastro"))
            # Sem data válida o edital fica sem data (o ano continua no campo ano): nada é inventado.
            data = data_plausivel(*datas)
            d = {
                "data": data,
                "ano": ano,
                "valor": None,
                "orgao": self.publicador,
                "pessoa": None,
                "categoria": cat,
                "numero": num,
                "data_acolhimento": data_iso(r.get("data_acolhimento")),
                "data_disputa": data_iso(r.get("data_disputa")),
                "objeto": obj,
                "resumo": (resumo or "")[:1000] or None,
                "titulo": f"{cat} {num}/{ano} · {obj or ''}".strip(" ·"),
                "link": f"{self.base_url}/concursos",
            }
            if recusada := data_recusada(data, *datas):
                d["data_invalida_na_origem"] = recusada
            itens.append((f"{ano}-conc-{cid}", d))
        return numerar_repetidas(sorted(itens, key=lambda x: x[0]))


# ---------------------------------------------------------------- Servidores da Câmara (Fiorilli)

class CamaraServidores(Servidores):
    """Folha mensal da Câmara Municipal de Taquarituba (Fiorilli), agregada sem nomes nem CPFs."""

    id = "camara_cargos"
    nome = "Servidores da Câmara Municipal por cargo"
    descricao = "Folha mensal agregada da Câmara (Fiorilli). Contagem por cargo e vínculos ativos sem identificação pessoal."
    publicador = "Câmara Municipal de Taquarituba"
    periodicidade = "Mensal"

    def escopos_padrao(self, hoje, desde=None):
        ultimo = hoje.replace(day=1) - dt.timedelta(days=1)
        inicio = max(2024, desde or hoje.year - 1)
        meses = {f"{a}-12" for a in range(inicio, hoje.year)}
        for _ in range(2):
            if ultimo.year >= inicio:
                meses.add(ultimo.strftime("%Y-%m"))
            ultimo = ultimo.replace(day=1) - dt.timedelta(days=1)
        return sorted(meses)

    def url(self, escopo):
        ano, mes = escopo.split("-")
        return ("https://taquaritubasp3.dcfiorilli.com.br:879/transparenciacamara/versaoJson/Pessoal/"
                f"?ConectarExercicio={ano}&Listagem=Servidores&Empresa=1&Ano={ano}&MesFinalPeriodo={mes}")


# ---------------------------------------------------------------- Scraper da Câmara Municipal

class CamaraProposicoes:
    """Scraper HTML da Câmara Municipal de Taquarituba: vereadores, pautas e proposições."""

    id = "camara_proposicoes"
    nome = "Câmara Municipal · vereadores, pautas e proposições"
    descricao = "Legislatura atual, pautas de sessões, projetos, indicações, requerimentos e moções da Câmara."
    publicador = "Câmara Municipal de Taquarituba"
    periodicidade = "Diária"
    base_url = "https://camarataquarituba.sp.gov.br/index1.php"

    PAG_VEREADORES = "T1RjPU9EZz1PVFU9T0dFPU9EWT1PR0k9T1RZPU9XST1PR1U9T1dVPQ=="
    PAG_PAUTAS = "T1RFPU9EUT1PVGc9T1RrPU9EWT1PV0U9TnpVPU9HVT1ZVEE9"
    PAG_INDIC_REQS = "T0RVPU9UST1PRFk9T1dFPU9UST1PR009T1RVPU9XUT1PVGc9T1dVPQ=="
    PAG_PROJETOS = "T1RFPU9UVT1PVEk9T0dZPU9HRT1PV0k9T1RZPQ=="

    TIPOS_PROJETOS = {
        "1": "Projeto de Lei",
        "2": "Projeto de Lei Complementar",
        "3": "Projeto de Resolução",
        "4": "Projeto de Decreto Legislativo",
        "5": "Proposta de Emenda à LOM",
        "8": "Projeto de Lei do Executivo",
        "9": "Projeto de Lei Complementar do Executivo",
    }

    TIPOS_ATOS = {
        "indicacoes": ("1", "Indicação"),
        "mocoes": ("2", "Moção"),
        "requerimentos": ("3", "Requerimento"),
    }

    def escopos_padrao(self, hoje, desde=None):
        ini = max(2024, desde or hoje.year - 1)
        escopos = ["vereadores", "pautas"]
        for a in range(ini, hoje.year + 1):
            escopos.extend([f"projetos-{a}", f"indicacoes-{a}", f"requerimentos-{a}", f"mocoes-{a}"])
        return escopos

    @staticmethod
    def _decodificar(raw):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace")

    def _get_html(self, params):
        raw = baixar_url(self.base_url, params=params, tentativas=4, timeout=30, accept="text/html")
        return self._decodificar(raw) if raw else ""

    @staticmethod
    def _paginas_extras(pag_html, limite):
        pags = sorted({int(p) for p in re.findall(r"data-pg=['\"](\d+)['\"]", pag_html) if int(p) > 1})
        return [p for p in pags if p <= limite]

    @staticmethod
    def _parse_vereadores(pag_html):
        leg_m = re.search(r"Vereadores eleitos para o mandato da\s*([^<]+)", pag_html, re.I)
        leg = _limpar_html_celula(leg_m.group(1)) if leg_m else "Legislatura atual"
        itens = []
        for row in re.findall(r'<tr[^>]*class=["\'][^"\']*link-vereador[^"\']*["\'][^>]*>(.*?)</tr>', pag_html, re.S | re.I):
            a_m = re.search(r'href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', row, re.S | re.I)
            if not a_m:
                continue
            href, label = a_m.group(1), _limpar_html_celula(a_m.group(2))
            idv_m = re.search(r"idver=(\d+)", href)
            idl_m = re.search(r"idleg=(\d+)", href)
            partes = [p.strip() for p in label.split(" - ")]
            nome = partes[0] if partes else label
            partido = partes[-1] if len(partes) >= 2 else None
            itens.append({
                "idver": idv_m.group(1) if idv_m else label,
                "idleg": idl_m.group(1) if idl_m else None,
                "nome": nome,
                "apelido": " - ".join(partes[1:-1]) if len(partes) >= 3 else None,
                "partido": partido,
                "legislatura": leg,
                "href": href,
            })
        return itens

    @staticmethod
    def _parse_pautas(pag_html):
        itens = []
        for tbl in re.findall(r'<table[^>]+class=["\'][^"\']*table-bordered[^"\']*["\'][^>]*>(.*?)</table>', pag_html, re.S | re.I):
            for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", tbl, re.S | re.I):
                tds = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S | re.I)
                if len(tds) < 2:
                    continue
                href_m = re.search(r'href=["\']([^"\']+)["\']', tds[0])
                id_m = re.search(r"\bid=(\d+)", href_m.group(1) if href_m else "")
                titulo = re.sub(r"<div[^>]*>Clique para visualizar.*?</div>", "", tds[0], flags=re.S | re.I)
                titulo = _limpar_html_celula(titulo)
                data_txt = _limpar_html_celula(tds[1])
                iso = _data_br_iso(data_txt)
                if not titulo or not iso:
                    continue
                itens.append({
                    "id": id_m.group(1) if id_m else f"{iso}-{len(itens)}",
                    "titulo": titulo,
                    "data": iso,
                    "data_hora": data_txt,
                    "href": href_m.group(1) if href_m else "",
                })
        return itens

    @staticmethod
    def _parse_cards(pag_html, tipo_padrao):
        itens = []
        for tbl in re.findall(r'<table[^>]+class=["\'][^"\']*table-bordered[^"\']*["\'][^>]*>(.*?)</table>', pag_html, re.S | re.I):
            for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", tbl, re.S | re.I):
                if "hrListagem" not in tr:
                    continue
                h4_top = re.search(r"<h4[^>]*>(.*?)</h4>", tr, re.S | re.I)
                cab = _limpar_html_celula(h4_top.group(1)) if h4_top else tipo_padrao
                data_m = re.search(r"<h4>\s*Data Inicial:\s*</h4>\s*([^<]+)", tr, re.S | re.I)
                sit_m = re.search(r"<h4>\s*Situa(?:ç|&ccedil;)ão\s*</h4>\s*([^<]+)", tr, re.S | re.I)
                aut_m = re.search(r"<h4>\s*Autor:\s*</h4>\s*([^<]+)", tr, re.S | re.I)
                em_m = re.search(r"<h4>\s*Ementa:\s*</h4>(.*?)</div>", tr, re.S | re.I)
                id_m = re.search(r'name=["\']id["\']\s+value=["\'](\d+)["\']', tr) or re.search(r"(?:id|idprojeto)=(\d+)", tr)
                det_m = re.search(r'href=["\']([^"\']*(?:id=|idprojeto=)[^"\']+)["\']', tr)
                data_iso_str = _data_br_iso(_limpar_html_celula(data_m.group(1))) if data_m else None
                itens.append({
                    "id": id_m.group(1) if id_m else f"{cab}",
                    "cabecalho": cab,
                    "tipo_ato": tipo_padrao,
                    "data": data_iso_str,
                    "situacao": _limpar_html_celula(sit_m.group(1)) if sit_m else None,
                    "autor": _limpar_html_celula(aut_m.group(1)) if aut_m else None,
                    "ementa": _limpar_html_celula(em_m.group(1)) if em_m else None,
                    "href": html.unescape(det_m.group(1)) if det_m else "",
                })
        return itens

    def baixar(self, escopo):
        if escopo == "vereadores":
            h = self._get_html({"pag": self.PAG_VEREADORES})
            rows = self._parse_vereadores(h)
            return json.dumps({"tipo": "vereadores", "itens": rows}, ensure_ascii=False).encode("utf-8")

        if escopo == "pautas":
            rows = []
            h1 = self._get_html({"pag": self.PAG_PAUTAS, "pg": "1"})
            rows.extend(self._parse_pautas(h1))
            for pg in self._paginas_extras(h1, 5):
                time.sleep(0.15)
                rows.extend(self._parse_pautas(self._get_html({"pag": self.PAG_PAUTAS, "pg": str(pg)})))
            return json.dumps({"tipo": "pautas", "itens": rows}, ensure_ascii=False).encode("utf-8")

        if "-" not in escopo:
            raise ValueError(f"Escopo inválido na Câmara: {escopo}")
        prefixo, ano = escopo.split("-", 1)
        rows = []
        if prefixo in self.TIPOS_ATOS:
            tp, nome_tp = self.TIPOS_ATOS[prefixo]
            base_p = {"pag": self.PAG_INDIC_REQS, "tp": tp, "ano": ano, "codAutor": "", "numFom": "", "ementaForm": "", "subtipo": ""}
            h1 = self._get_html({**base_p, "pg": "1"})
            rows.extend(self._parse_cards(h1, nome_tp))
            for pg in self._paginas_extras(h1, 25):
                time.sleep(0.15)
                rows.extend(self._parse_cards(self._get_html({**base_p, "pg": str(pg)}), nome_tp))
            return json.dumps({"tipo": prefixo, "ano": int(ano), "itens": rows}, ensure_ascii=False).encode("utf-8")

        if prefixo == "projetos":
            for tp, nome_tp in self.TIPOS_PROJETOS.items():
                base_p = {"pag": self.PAG_PROJETOS, "view": "getTPT", "tp": tp, "ano": ano, "codAutor": "", "numFom": "", "ementaForm": ""}
                h1 = self._get_html({**base_p, "pg": "1"})
                rows.extend(self._parse_cards(h1, nome_tp))
                for pg in self._paginas_extras(h1, 15):
                    time.sleep(0.15)
                    rows.extend(self._parse_cards(self._get_html({**base_p, "pg": str(pg)}), nome_tp))
                time.sleep(0.1)
            return json.dumps({"tipo": "projetos", "ano": int(ano), "itens": rows}, ensure_ascii=False).encode("utf-8")

        raise ValueError(f"Escopo desconhecido na Câmara: {escopo}")

    def limpar(self, escopo, bruto):
        j = json.loads(bruto.decode("utf-8"))
        tipo = j.get("tipo")
        hoje_ano = dt.date.today().year
        itens = []

        if tipo == "vereadores":
            for v in j.get("itens") or []:
                href = v.get("href") or f"?pag={self.PAG_VEREADORES}"
                d = {
                    "data": f"{hoje_ano}-01-01",
                    "ano": hoje_ano,
                    "valor": None,
                    "orgao": self.publicador,
                    "pessoa": v.get("nome"),
                    "partido": v.get("partido"),
                    "apelido": v.get("apelido"),
                    "legislatura": v.get("legislatura"),
                    "tipo_ato": "Vereador",
                    "titulo": f"Vereador · {v.get('nome')} ({v.get('partido') or '-'})",
                    "link": f"{self.base_url}{href}" if href.startswith("?") else href,
                }
                itens.append((f"ver-{v.get('idver')}", d))
            return numerar_repetidas(sorted(itens, key=lambda x: x[0]))

        if tipo == "pautas":
            for p in j.get("itens") or []:
                href = p.get("href") or f"?pag={self.PAG_PAUTAS}"
                d = {
                    "data": p["data"],
                    "ano": int(p["data"][:4]),
                    "valor": None,
                    "orgao": self.publicador,
                    "pessoa": None,
                    "tipo_ato": "Pauta de Sessão",
                    "data_hora": p.get("data_hora"),
                    "titulo": f"Pauta · {p['titulo']} · {p['data']}",
                    "link": f"{self.base_url}{href}" if href.startswith("?") else href,
                }
                itens.append((f"pauta-{p['id']}", d))
            return numerar_repetidas(_sem_copias(sorted(itens, key=lambda x: x[0])))

        ano = int(j.get("ano") or hoje_ano)
        for row in j.get("itens") or []:
            data = row.get("data")      # sem data na origem fica sem data; o ano do escopo vai em ano
            href = row.get("href") or ""
            cab = row.get("cabecalho") or row.get("tipo_ato") or "Proposição"
            em = row.get("ementa") or ""
            d = {
                "data": data,
                "ano": int(data[:4]) if data else ano,
                "valor": None,
                "orgao": self.publicador,
                "pessoa": row.get("autor"),
                "tipo_ato": row.get("tipo_ato"),
                "situacao": row.get("situacao"),
                "ementa": em or None,
                "titulo": f"{cab} · {em[:120]}" if em else cab,
                "link": f"{self.base_url}{href}" if href.startswith("?") else f"{self.base_url}?pag={self.PAG_PROJETOS}",
            }
            itens.append((f"{tipo}-{ano}-{row.get('id')}", d))
        return numerar_repetidas(_sem_copias(sorted(itens, key=lambda x: x[0])))


# ---------------------------------------------------------------- TCE-SP IEG-M

_CACHE_IEGM = {}


class TCEIegm:
    """Índice de Efetividade da Gestão Municipal (IEG-M) do TCE-SP, uma faixa por dimensão e exercício."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    id = "tce_iegm"
    nome = "Índice de Efetividade da Gestão Municipal (IEG-M / TCE-SP)"
    descricao = ("Faixas de conceito geral e sete dimensões setoriais (i-Plan, i-Fiscal, i-Educ, i-Saúde, i-Amb, "
                 "i-Cidade, i-Gov TI) por exercício avaliado, desde 2014. A data é o fim do exercício avaliado.")
    publicador = "Tribunal de Contas do Estado de São Paulo (TCE-SP)"
    periodicidade = "Anual"
    url_mapa = "https://iegm.tce.sp.gov.br/"
    # Consulta usada pelo próprio painel público (botão de exportar as faixas de todos os municípios),
    # com o acesso anônimo que o painel aplica a qualquer visitante.
    url_dados = ("https://painel.tce.sp.gov.br/pentaho/plugin/cda/api/doQuery?path=/public/ieg_m/iegm.cda"
                 "&dataAccessId=faixaTodosMunicipiosPeriodo&parampExercicio_mapa={ano}&parampRegiao=-1"
                 "&userid=anony&password=zero")
    ANO_INICIAL = 2014

    NOTAS = {"A": 5, "B+": 4, "B": 3, "C+": 2, "C": 1}
    # indicador: (coluna na consulta, sigla, nome)
    DIMENSOES = {
        "iEgm": ("iegm", "IEG-M Geral", "Índice de Efetividade da Gestão Municipal"),
        "iPlanejamento": ("iplanejamento", "i-Plan", "Planejamento"),
        "iFiscal": ("ifiscal", "i-Fiscal", "Gestão Fiscal"),
        "iEduc": ("ieduc", "i-Educ", "Educação"),
        "iSaude": ("isaude", "i-Saúde", "Saúde"),
        "iAmb": ("iamb", "i-Amb", "Meio Ambiente"),
        "iCidade": ("icidade", "i-Cidade", "Cidades Protegidas"),
        "iGov": ("igov", "i-Gov TI", "Governança em Tecnologia da Informação"),
    }

    def escopos_padrao(self, hoje, desde=None):
        # O exercício avaliado é publicado no ano seguinte. A rotina revisita os três últimos.
        # A carga histórica traz a série inteira, que é curta (uma consulta por exercício).
        ini = self.ANO_INICIAL if desde else hoje.year - 3
        return [str(a) for a in range(ini, hoje.year)]

    def url(self, escopo):
        return self.url_dados.format(ano=int(escopo))

    def baixar(self, escopo):
        url = self.url(escopo)
        if url not in _CACHE_IEGM:      # a mesma resposta traz os 644 municípios
            _CACHE_IEGM[url] = baixar_url(url, timeout=90)
        return _CACHE_IEGM[url]

    def limpar(self, escopo, bruto):
        if not bruto:
            raise ValueError(f"IEG-M sem resposta para {escopo}")
        j = json.loads(bruto.decode("utf-8"))
        colunas = [str(m.get("colName")) for m in j.get("metadata") or []]
        faltam = {"exercicio_ref", "ano_apuracao", "codigo_municipio"} | {c for c, _, _ in self.DIMENSOES.values()}
        if not faltam <= set(colunas):
            raise ValueError("Formato inesperado na consulta do IEG-M")
        linhas = [dict(zip(colunas, r)) for r in j.get("resultset") or []]
        if not linhas:
            # Exercício ainda não publicado: os dois últimos podem estar vazios sem ser erro.
            if int(escopo) >= dt.date.today().year - 2:
                return []
            raise ValueError(f"IEG-M sem municípios no exercício {escopo}")
        minhas = [r for r in linhas if str(r["codigo_municipio"]) == self.ibge]
        if len(minhas) != 1:
            raise ValueError(f"Município {self.ibge} ausente ou repetido no IEG-M {escopo}")
        r = minhas[0]
        ano = int(escopo)
        if r["exercicio_ref"] != ano:
            raise ValueError("Exercício divergente no IEG-M")
        itens = []
        for pref, (coluna, sigla, nome) in self.DIMENSOES.items():
            conceito = limpar_texto(r.get(coluna))
            if not conceito:
                continue
            if conceito not in self.NOTAS:
                raise ValueError(f"Faixa desconhecida no IEG-M: {conceito}")
            itens.append((f"{ano}-{pref}", {
                "data": f"{ano}-12-31",
                "ano": ano,
                "ano_apuracao": r["ano_apuracao"],
                "indicador": pref,
                "conta": f"{sigla} · {nome}",
                "conceito": conceito,
                "medida": self.NOTAS[conceito],
                "unidade": "faixa (1=C .. 5=A)",
                "valor": None,
                "orgao": self.publicador,
                "pessoa": None,
                "titulo": f"{ano} · {sigla} ({nome}) · Conceito {conceito}",
                # O mapa da página inicial do painel mostra só 2020. A origem conferível é a consulta do exercício.
                "painel": self.url_mapa,
                "link": self.url(escopo),
            }))
        if not itens:
            raise ValueError("Nenhuma dimensão IEG-M extraída")
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- SINISA Drenagem / Águas Pluviais

class SinisaDrenagem:
    """Indicadores de drenagem e manejo das águas pluviais urbanas (SINISA)."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    id = "sinisa_drenagem"
    nome = "Drenagem e manejo de águas pluviais (SINISA)"
    descricao = "Pavimentação urbana, redes pluviais, canais, despesas e risco de inundação (SINISA Águas Pluviais)."
    publicador = "Ministério das Cidades · SINISA"
    periodicidade = "Anual"
    url_zip = ("https://www.gov.br/cidades/pt-br/acesso-a-informacao/acoes-e-programas/"
               "saneamento/sinisa/resultados-sinisa/SINISA_AGUASPLUVIAIS_Informacoes_Indicadores_2025.zip")

    def escopos_padrao(self, hoje, desde=None):
        return ["2024"]

    def baixar(self, escopo):
        zb = _baixar_zip_cache(self.url_zip)
        with zipfile.ZipFile(io.BytesIO(zb)) as outer:
            inner_name = [n for n in outer.namelist() if "Indicadores" in n and n.endswith(".zip")][0]
            inner_bytes = outer.read(inner_name)
        codigos, titulos, unidades, alvo = {}, {}, {}, None
        for r in _ler_xlsx_zip(inner_bytes, lambda n: "Indicadores" in n):
            linha = None
            # Identifica linhas de cabeçalho (8 títulos, 10 unidades, 11 códigos) e linha do município
            if r.get("A") == "Código IBGE":
                titulos = r
            elif r.get("J") == "POP_TOT" and r.get("N") == "%":
                unidades = r
            elif r.get("N") == "IGE0001":
                codigos = r
            elif r.get("A") == self.ibge:
                alvo = r
                break
        if not alvo or not codigos:
            raise ValueError(f"Município {self.ibge} ausente no SINISA Drenagem")
        return json.dumps({
            "ibge": self.ibge, "ano": int(escopo),
            "codigos": codigos, "titulos": titulos, "unidades": unidades, "valores": alvo,
        }, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        j = json.loads(bruto.decode("utf-8"))
        valores = j.get("valores") or {}
        if str(valores.get("A")) != self.ibge:
            raise ValueError("Município divergente no SINISA Drenagem")
        ano = int(j["ano"])
        prestador = limpar_texto(valores.get("G")) or f"Município de {self.municipio}"
        itens = []
        for col, cod in j["codigos"].items():
            if not isinstance(cod, str) or not re.fullmatch(r"I[A-Z]{2}\d{4}", cod):
                continue
            num = _numero_ou_none(valores.get(col))
            if num is None:
                continue
            titulo_ind = limpar_texto(j["titulos"].get(col)) or cod
            unid = limpar_texto(j["unidades"].get(col)) or "Índice"
            itens.append((f"{ano}-{cod}", {
                "data": f"{ano}-12-31", "ano": ano, "indicador": cod,
                "conta": titulo_ind, "medida": num, "unidade": unid,
                "prestador": prestador, "valor": None,
                "orgao": self.publicador, "pessoa": None,
                "titulo": f"{ano} · {cod} ({titulo_ind[:80]}) · {num} {unid}",
                "link": self.url_zip,
            }))
        if not itens:
            raise ValueError("Sem indicadores numéricos no SINISA Drenagem")
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- FNDE PNATE (Transporte Escolar)

class FNDEPnate:
    """Repasses do FNDE para transporte escolar (PNATE) em Taquarituba."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    detalhar = True     # False guarda só o total do ano (usado nos municípios vizinhos)
    id = "fnde_pnate"
    nome = "Repasses do FNDE para transporte escolar (PNATE)"
    descricao = "Ordens bancárias e total anual do Programa Nacional de Apoio ao Transporte do Escolar (PNATE)."
    publicador = "FNDE · Liberações SIGEF"
    periodicidade = "Mensal (parcelas anuais)"
    url_form = "https://www.fnde.gov.br/pls/simad/internet_fnde.liberacoes_result_pc"

    def escopos_padrao(self, hoje, desde=None):
        ini = max(2022, desde or hoje.year - 1)
        return [str(a) for a in range(ini, hoje.year + 1)]

    def baixar(self, escopo):
        dados = urllib.parse.urlencode({
            "p_ano": int(escopo), "p_verifica": "sigef", "p_programa": "D8",
            "p_cgc": "", "p_uf": "SP", "p_municipio": self.ibge[:6], "p_tp_entidade": "02",
        }).encode("latin-1")
        req = urllib.request.Request(self.url_form, data=dados, headers={"User-Agent": "acervo-transparencia/1.0"})
        for i in range(4):
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    return r.read()
            except OSError:
                if i == 3:
                    raise
                time.sleep(3 * (i + 1))

    def limpar(self, escopo, bruto):
        txt = bruto.decode("latin-1", errors="replace")
        ordens = ordens_fnde(txt, _limpar_html_celula)
        if not ordens:
            if int(escopo) >= dt.date.today().year:
                return []
            raise ValueError(f"Sem liberações PNATE para {self.municipio}/{escopo}")

        total = round(sum(o["valor"] for o in ordens), 2)
        itens = [(f"{escopo}-pnate_total", {
            "data": f"{escopo}-12-31", "ano": int(escopo), "indicador": "pnate_total",
            "conta": "Repasses FNDE · PNATE (Transporte Escolar)",
            "medida": total, "unidade": "BRL", "valor": None,
            "orgao": f"Prefeitura de {self.municipio}", "pessoa": "FNDE · PNATE",
            "ordens": len(ordens),
            "titulo": f"{escopo} · PNATE (Transporte Escolar) · R$ {total:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
            "link": "https://www.fnde.gov.br/pls/simad/internet_fnde.LIBERACOES_01_PC",
        })]
        det = [(f"{escopo}-ob-{o['ordem']}-{o['parcela']}-{o['data']}", {
            "data": o["data"], "ano": int(escopo), "valor": o["valor"],
            "orgao": f"Prefeitura de {self.municipio}", "pessoa": "FNDE · PNATE",
            "parcela": o["parcela"], "ordem_bancaria": o["ordem"], "modalidade_fnde": o["modalidade"],
            "titulo": f"PNATE · parcela {o['parcela']} · OB {o['ordem']}",
            "link": "https://www.fnde.gov.br/pls/simad/internet_fnde.LIBERACOES_01_PC",
        }) for o in ordens]
        return itens + numerar_repetidas(sorted(det, key=lambda x: x[0])) if self.detalhar else itens


# ---------------------------------------------------------------- MDS Proteção Social (CadÚnico, Bolsa Família, BPC)

class MDSProtecaoSocial:
    """Séries mensais do CadÚnico, Bolsa Família e BPC e equipamentos SUAS em Taquarituba."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    id = "mds_protecao"
    nome = "Proteção Social · CadÚnico, Bolsa Família, BPC e SUAS"
    descricao = "Famílias no CadÚnico, beneficiários do Bolsa Família e BPC, e unidades socioassistenciais (MDS SAGI)."
    publicador = "Ministério do Desenvolvimento e Assistência Social (MDS · SAGI)"
    periodicidade = "Mensal"

    CAMPOS = {
        "cadun_familias": ("cadun_qtd_familias_cadastradas_i", "CadÚnico · Famílias cadastradas", "familias"),
        "cadun_pessoas": ("cadun_qtd_pessoas_cadastradas_i", "CadÚnico · Pessoas cadastradas", "pessoas"),
        "cadun_atualizadas": ("cadun_qtd_familias_atualizadas_i", "CadÚnico · Famílias com cadastro atualizado", "familias"),
        "cadun_taxa_atualizacao": ("cadun_taxa_atualizacao_cadastral_d", "CadÚnico · Taxa de atualização cadastral", "%"),
        "cadun_extrema_pobreza": ("cadun_qtde_fam_sit_extrema_pobreza_s", "CadÚnico · Famílias em extrema pobreza", "familias"),
        "cadun_pobreza": ("cadun_qtde_fam_sit_pobreza_s", "CadÚnico · Famílias em pobreza", "familias"),
        "pbf_familias": ("qtd_familias_beneficiarias_bolsa_familia_i", "Bolsa Família · Famílias beneficiárias", "familias"),
        "pbf_pessoas": ("cadunico_tot_pes_pbf_i", "Bolsa Família · Pessoas beneficiárias", "pessoas"),
        "pbf_valor_medio": ("pbf_vlr_medio_benef_f", "Bolsa Família · Valor médio do benefício", "BRL"),
        "pbf_rf_mulher_pct": ("pbf_perc_familias_benef_rf_mulher_d", "Bolsa Família · Responsável familiar mulher", "%"),
        "bpc_total": ("bpc_ben_i", "BPC · Beneficiários totais", "pessoas"),
        "bpc_idosos": ("bpc_idoso_ben_i", "BPC · Beneficiários idosos", "pessoas"),
        "bpc_pcd": ("bpc_pcd_ben_i", "BPC · Pessoas com deficiência", "pessoas"),
        "bpc_valor": ("bpc_val_f", "BPC · Valor total mensal pago", "BRL"),
    }

    def escopos_padrao(self, hoje, desde=None):
        ini = max(2022, desde or hoje.year - 1)
        return ["equipamentos"] + [str(a) for a in range(ini, hoje.year + 1)]

    def baixar(self, escopo):
        cod6 = self.ibge[:6]
        if escopo == "equipamentos":
            url = f"https://aplicacoes.mds.gov.br/sagi/servicos/equipamentos?q=ibge:{cod6}&wt=json&rows=100"
            return baixar_url(url, timeout=45)
        url = f"https://aplicacoes.mds.gov.br/sagi/servicos/misocial?q=codigo_ibge:{cod6}+AND+anomes_s:{escopo}*&wt=json&rows=24&sort=anomes_s+asc"
        return baixar_url(url, timeout=45)

    def limpar(self, escopo, bruto):
        j = json.loads(bruto.decode("utf-8"))
        docs = (j.get("response") or {}).get("docs") or []
        itens = []
        if escopo == "equipamentos":
            for doc in docs:
                if str(doc.get("ibge")) != self.ibge[:6]:
                    continue
                eid = doc.get("id")
                nome = limpar_texto(doc.get("nome")) or "Equipamento SUAS"
                tipo = limpar_texto(doc.get("tipo_equipamento")) or "SUAS"
                data = data_iso(doc.get("data_atualizacao")) or f"{dt.date.today().year}-01-01"
                itens.append((f"equip-{eid}", {
                    "data": data, "ano": int(data[:4]), "valor": None,
                    "orgao": self.publicador, "pessoa": None,
                    "tipo_equipamento": tipo,
                    "bairro": limpar_texto(doc.get("bairro")),
                    "endereco": limpar_texto(doc.get("endereco")),
                    "titulo": f"{tipo} · {nome}",
                    "link": "https://aplicacoes.mds.gov.br/sagi/servicos/equipamentos",
                }))
            return sorted(itens, key=lambda x: x[0])

        for doc in docs:
            anomes = str(doc.get("anomes_s") or "")
            if not re.fullmatch(r"\d{6}", anomes):
                continue
            comp = f"{anomes[:4]}-{anomes[4:]}"
            data = f"{comp}-01"
            ano = int(anomes[:4])
            # Calcula valor aproximado mensal de repasse do PBF sem usar pbf_vlr_repassado_d (inconsistente no Solr)
            pbf_fam = doc.get("qtd_familias_beneficiarias_bolsa_familia_i")
            pbf_med = doc.get("pbf_vlr_medio_benef_f")
            for cod, (orig, conta, unid) in self.CAMPOS.items():
                val = doc.get(orig)
                if val in (None, "", 0, 0.0):
                    continue
                val_num = round(float(val), 2) if unid in ("%", "BRL") else int(val)
                if val_num <= 0:
                    continue
                itens.append((f"{anomes}-{cod}", {
                    "data": data, "ano": ano, "competencia": comp,
                    "indicador": cod, "conta": conta, "medida": val_num, "unidade": unid,
                    "valor": val_num if cod == "bpc_valor" else None,
                    "orgao": self.publicador, "pessoa": None,
                    "titulo": f"{comp} · {conta} · {val_num} {unid}",
                    "link": "https://aplicacoes.mds.gov.br/sagi/servicos/misocial",
                }))
            if pbf_fam and pbf_med and float(pbf_med) > 0:
                est = round(int(pbf_fam) * float(pbf_med), 2)
                itens.append((f"{anomes}-pbf_repasse_estimado", {
                    "data": data, "ano": ano, "competencia": comp,
                    "indicador": "pbf_repasse_estimado",
                    "conta": "Bolsa Família · Valor mensal (famílias × benefício médio)",
                    "medida": est, "unidade": "BRL", "valor": est,
                    "orgao": self.publicador, "pessoa": None,
                    "titulo": f"{comp} · Bolsa Família repasse mensal · R$ {est:,.2f}",
                    "link": "https://aplicacoes.mds.gov.br/sagi/servicos/misocial",
                }))
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- IBGE Demografia (Censo 2022)

class IBGEDemografia:
    """Estrutura demográfica de Taquarituba no Censo 2022 (urbano/rural, cor/raça, alfabetização, pirâmide)."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    id = "ibge_demografia"
    nome = "Demografia de Taquarituba (Censo 2022 · IBGE)"
    descricao = "População urbana/rural, cor ou raça, alfabetização (15+) e pirâmide etária quinquenal do Censo 2022."
    publicador = "IBGE · Censo Demográfico"
    periodicidade = "Censitária"

    URLS = {
        "urbano_rural": "https://servicodados.ibge.gov.br/api/v3/agregados/9923/periodos/2022/variaveis/93?localidades=N6[{ibge}]&classificacao=1[all]",
        "cor_raca": "https://servicodados.ibge.gov.br/api/v3/agregados/9605/periodos/2022/variaveis/93?localidades=N6[{ibge}]&classificacao=86[all]",
        "alfabetizacao": "https://servicodados.ibge.gov.br/api/v3/agregados/9543/periodos/2022/variaveis/2513?localidades=N6[{ibge}]",
        "idade_sexo": "https://servicodados.ibge.gov.br/api/v3/agregados/9514/periodos/2022/variaveis/93?localidades=N6[{ibge}]&classificacao=2[4,5]|287[all]",
    }
    _RX_FAIXA = re.compile(r"^(?:\d+ a \d+ anos|100 anos ou mais|Total)$", re.I)

    def escopos_padrao(self, hoje, desde=None):
        return list(self.URLS)

    def url(self, escopo):
        return self.URLS[escopo].format(ibge=self.ibge)

    def baixar(self, escopo):
        return baixar_url(self.url(escopo), timeout=45)

    def limpar(self, escopo, bruto):
        campo, = json.loads(bruto.decode("utf-8"))
        unid = "percentual" if campo.get("unidade") == "%" else "pessoas"
        itens = []
        for res in campo.get("resultados") or []:
            classes = res.get("classificacoes") or []
            serie_local, = res.get("series") or []
            if str((serie_local.get("localidade") or {}).get("id")) != self.ibge:
                raise ValueError("Localidade divergente na demografia")
            if escopo == "idade_sexo":
                c_sexo = next((list(c["categoria"].items())[0] for c in classes if c["id"] == "2"), None)
                c_id = next((list(c["categoria"].items())[0] for c in classes if c["id"] == "287"), None)
                if not c_sexo or not c_id or not self._RX_FAIXA.match(c_id[1]):
                    continue
                cod = f"idade_{c_sexo[0]}_{c_id[0]}"
                nome = f"{c_sexo[1]} · {c_id[1]}"
            elif classes:
                (cid_cat, nome_cat), = classes[0]["categoria"].items()
                cod = f"{escopo}_{cid_cat}"
                nome = f"{escopo} · {nome_cat}"
            else:
                cod = f"{escopo}_total"
                nome = campo.get("variavel") or escopo
            for ano, n in (serie_local.get("serie") or {}).items():
                num = _numero_ou_none(n)
                if num is None:
                    continue
                itens.append((f"{ano}-{cod}", {
                    "data": f"{ano}-01-01", "ano": int(ano), "indicador": cod,
                    "conta": nome, "medida": num, "unidade": unid, "valor": None,
                    "orgao": "IBGE", "pessoa": None,
                    "titulo": f"{ano} · {nome} · {num} {unid}",
                    "link": self.url(escopo),
                }))
        if not itens:
            raise ValueError(f"Sem dados em {escopo}")
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- IBGE Economia & Agropecuária

class IBGEEconomiaAgro:
    """Empresas (CEMPRE), lavouras (PAM) e pecuária (PPM) de Taquarituba via IBGE SIDRA."""

    ibge = IBGE_TAQUARITUBA
    municipio = "Taquarituba"
    id = "ibge_economia"
    nome = "Economia formal e agropecuária de Taquarituba (IBGE)"
    descricao = ("Unidades locais, pessoal ocupado e salários (CEMPRE), produção agrícola (PAM) e rebanhos/leite (PPM). "
                 "O CEMPRE tem duas séries que não se emendam: até 2021 e de 2022 em diante.")
    publicador = "IBGE · CEMPRE / PAM / PPM"
    periodicidade = "Anual"

    URLS = {
        "cempre": "https://servicodados.ibge.gov.br/api/v3/agregados/1685/periodos/-6/variaveis/706|707|662|1606?localidades=N6[{ibge}]",
        # A tabela 1685 termina em 2021. O IBGE publica 2022 em diante na 9509, com outra metodologia
        # (as unidades locais de Taquarituba vão de 1.319 em 2021 para 2.536 em 2022). Fica em série separada.
        "cempre_2022": "https://servicodados.ibge.gov.br/api/v3/agregados/9509/periodos/-6/variaveis/706|707|662|1606?localidades=N6[{ibge}]",
        "pam": "https://servicodados.ibge.gov.br/api/v3/agregados/5457/periodos/-5/variaveis/215|216?localidades=N6[{ibge}]&classificacao=782[all]",
        "ppm_rebanhos": "https://servicodados.ibge.gov.br/api/v3/agregados/3939/periodos/-5/variaveis/105?localidades=N6[{ibge}]&classificacao=79[all]",
        "ppm_animal": "https://servicodados.ibge.gov.br/api/v3/agregados/74/periodos/-5/variaveis/106|215?localidades=N6[{ibge}]&classificacao=80[all]",
    }
    SUFIXO_CONTA = {"cempre_2022": " (série desde 2022, tabela 9509)"}

    def escopos_padrao(self, hoje, desde=None):
        return list(self.URLS)

    def url(self, escopo):
        return self.URLS[escopo].format(ibge=self.ibge)

    def baixar(self, escopo):
        return baixar_url(self.url(escopo), timeout=60)

    def limpar(self, escopo, bruto):
        itens = []
        for campo in json.loads(bruto.decode("utf-8")):
            vid = campo["id"]
            var_nome = (limpar_texto(campo.get("variavel")) or vid) + self.SUFIXO_CONTA.get(escopo, "")
            unid = limpar_texto(campo.get("unidade")) or "unidades"
            for res in campo.get("resultados") or []:
                classes = res.get("classificacoes") or []
                serie_local, = res.get("series") or []
                if str((serie_local.get("localidade") or {}).get("id")) != self.ibge:
                    raise ValueError("Localidade divergente em economia")
                if classes:
                    (cid_cat, nome_cat), = classes[0]["categoria"].items()
                    cod = f"{escopo}_v{vid}_{cid_cat}"
                    conta = f"{var_nome} · {nome_cat}"
                else:
                    cod = f"{escopo}_v{vid}"
                    conta = var_nome
                for ano, val in (serie_local.get("serie") or {}).items():
                    num = _numero_ou_none(val)
                    if num is None or num == 0:
                        continue
                    itens.append((f"{ano}-{cod}", {
                        "data": f"{ano}-01-01", "ano": int(ano), "indicador": cod,
                        "conta": conta, "medida": num, "unidade": unid, "valor": None,
                        "orgao": "IBGE", "pessoa": None,
                        "titulo": f"{ano} · {conta} · {num} {unid}",
                        "link": self.url(escopo),
                    }))
        if not itens:
            raise ValueError(f"Sem dados econômicos em {escopo}")
        return sorted(itens, key=lambda x: x[0])


# ---------------------------------------------------------------- PNCP Itens e Preços Unitários

class PNCPItens:
    """Itens e preços unitários das compras da Prefeitura no PNCP por mês."""

    id = "pncp_itens"
    nome = "Itens e preços unitários de compras (PNCP)"
    descricao = "Descrição, unidade de medida, quantidade e valores estimado e homologado por item contratado."
    publicador = "Portal Nacional de Contratações Públicas (PNCP)"
    periodicidade = "Diária"

    def escopos_padrao(self, hoje, desde=None):
        meses = []
        if desde:
            ano_i = max(2023, desde)
            for a in range(ano_i, hoje.year + 1):
                for m in range(1, 13):
                    if (a, m) <= (hoje.year, hoje.month):
                        meses.append(f"{a}-{m:02d}")
            return meses
        ant = hoje.replace(day=1) - dt.timedelta(days=1)
        for d in sorted({ant, hoje}):
            if d.year >= 2023:
                meses.append(d.strftime("%Y-%m"))
        return sorted(set(meses))

    def baixar(self, escopo):
        ano, mes = map(int, escopo.split("-"))
        ini = f"{ano}{mes:02d}01"
        prox = dt.date(ano + (mes == 12), 1 if mes == 12 else mes + 1, 1) - dt.timedelta(days=1)
        hoje = dt.date.today()
        fim = min(prox, hoje).strftime("%Y%m%d")
        if ini > fim:
            return b"[]"
        compras = []
        if banco.ARQUIVO_BANCO.is_file():
            con = banco.conectar(somente_leitura=True)
            try:
                for (texto,) in con.execute(
                    "SELECT v.dados FROM registros r JOIN versoes v USING(hash) "
                    "WHERE r.fonte='pncp_licitacoes' AND r.removido=0 AND substr(r.data,1,7)=? ORDER BY r.id",
                    (escopo,),
                ):
                    d = json.loads(texto)
                    m = re.search(r"/editais/\d+/(\d+)/(\d+)", d.get("link") or "")
                    if m:
                        compras.append({
                            "anoCompra": int(m.group(1)),
                            "sequencialCompra": int(m.group(2)),
                            "numeroCompra": d.get("numero"),
                            "dataPublicacaoPncp": d.get("data"),
                            "unidadeOrgao": {"nomeUnidade": d.get("orgao")},
                        })
            finally:
                con.close()
        elif not banco.ARQUIVO_BANCO.is_file():
            for cod in (4, 6, 8, 9):
                time.sleep(1.0)
                compras += paginar_pncp("contratacoes/publicacao", {
                    "dataInicial": ini, "dataFinal": fim, "cnpj": CNPJ_PREFEITURA,
                    "codigoModalidadeContratacao": cod,
                })
        saida = []
        for c in compras:
            a = c.get("anoCompra")
            s = c.get("sequencialCompra")
            if not a or not s:
                continue
            lista, pg, numeros = [], 1, set()
            while True:
                time.sleep(0.15)
                b_it = baixar_url(f"{PNCP_API}/pncp/v1/orgaos/{CNPJ_PREFEITURA}/compras/{a}/{s}/itens",
                                  params={"pagina": pg, "tamanhoPagina": 100}, tentativas=3, timeout=45)
                if b_it is None:
                    break
                if not b_it:
                    raise ValueError(f"PNCP: resposta vazia na compra {a}/{s}, página {pg}")
                lote = json.loads(b_it.decode("utf-8"))
                if not isinstance(lote, list):
                    raise ValueError(f"PNCP: itens da compra {a}/{s} em formato inesperado")
                if not lote:
                    break
                for item in lote:
                    numero = item.get("numeroItem") if isinstance(item, dict) else None
                    if type(numero) is not int or numero < 1:
                        raise ValueError(f"PNCP: número de item inválido na compra {a}/{s}, página {pg}")
                    if numero in numeros:
                        raise ValueError(f"PNCP: item {numero} repetido na compra {a}/{s}, página {pg}")
                    numeros.add(numero)
                lista.extend(lote)
                if len(lote) < 100:
                    break
                pg += 1
            for it in lista:
                resultados = []
                if it.get("temResultado"):
                    time.sleep(0.1)
                    num_it = it.get("numeroItem")
                    b_r = baixar_url(f"{PNCP_API}/pncp/v1/orgaos/{CNPJ_PREFEITURA}/compras/{a}/{s}/itens/{num_it}/resultados",
                                     tentativas=2, timeout=30, aceitar_404=False)
                    resultados = json.loads(b_r.decode("utf-8")) if b_r else None
                    if not isinstance(resultados, list) or not resultados:
                        raise ValueError(f"PNCP: resultado anunciado e não recebido para o item {a}/{s}/{num_it}")
                # Um item pode ter mais de um resultado (quantidade rateada entre fornecedores): guarda todos.
                saida.append({
                    "compra": c,
                    "item": it,
                    "resultados": resultados,
                })
        return json.dumps(saida, ensure_ascii=False).encode("utf-8")

    def limpar(self, escopo, bruto):
        itens = []
        for row in json.loads(bruto.decode("utf-8")):
            c = row.get("compra") or {}
            it = row.get("item") or {}
            # Brutos antigos guardavam só o primeiro resultado em "resultado".
            resultados = row.get("resultados")
            if resultados is None:
                resultados = [row["resultado"]] if row.get("resultado") else []
            resultados = [x for x in resultados if isinstance(x, dict)]
            a = c.get("anoCompra") or it.get("anoCompra")
            s = c.get("sequencialCompra") or it.get("sequencialCompra")
            num = it.get("numeroItem")
            if not a or not s or num is None:
                continue
            desc = limpar_texto(it.get("descricao")) or "Item PNCP"
            unid = limpar_texto(it.get("unidadeMedida"))
            qtd = it.get("quantidade")
            v_unit_est = it.get("valorUnitarioEstimado")
            v_tot_est = it.get("valorTotal")
            totais = [x.get("valorTotalHomologado") for x in resultados]
            # Soma só se todos os resultados trazem o total; um sem valor deixa o item sem total (não vira zero).
            v_tot_hom = (round(sum(float(t) for t in totais), 2)
                         if totais and all(isinstance(t, (int, float)) for t in totais) else None)
            unitarios = {x.get("valorUnitarioHomologado") for x in resultados}
            v_unit_hom = unitarios.pop() if len(unitarios) == 1 else None
            fornecedores = [limpar_texto(x.get("nomeRazaoSocialFornecedor")) for x in resultados]
            fornecedores = list(dict.fromkeys(f for f in fornecedores if f))
            forn = " / ".join(fornecedores) or None
            docs = []
            for x in resultados:
                dg = re.sub(r"\D", "", x.get("niFornecedor") or "")
                docs.append(formatar_cnpj(dg) if len(dg) == 14 else (mascarar_cpf(dg) if len(dg) == 11 else dg or None))
            docs = list(dict.fromkeys(d for d in docs if d))
            forn_doc = " / ".join(docs) or None
            data = data_iso(c.get("dataPublicacaoPncp") or it.get("dataInclusao"))
            orgao = limpar_texto((c.get("unidadeOrgao") or {}).get("nomeUnidade")) or "Prefeitura de Taquarituba"
            valor_ref = v_tot_hom if v_tot_hom is not None else v_tot_est
            d = {
                "data": data,
                "ano": int(a),
                "competencia": escopo,
                "valor": round(float(valor_ref), 2) if valor_ref is not None else None,
                "orgao": orgao,
                "pessoa": forn,
                "fornecedor_documento": forn_doc,
                "ano_compra": a,
                "sequencial_compra": s,
                "numero_compra": limpar_texto(c.get("numeroCompra")),
                "numero_item": num,
                "descricao": desc[:600],
                "unidade_medida": unid,
                "quantidade": qtd,
                "valor_unitario_estimado": v_unit_est,
                "valor_total_estimado": v_tot_est,
                "valor_unitario_homologado": v_unit_hom,
                "valor_total_homologado": v_tot_hom,
                "tem_resultado": bool(resultados),
                # Situação do item na origem (Em andamento, Homologado, Deserto, Fracassado, Cancelado...):
                # é o que mostra uma licitação parada, que só valor_homologado vazio não distingue.
                "situacao_item": limpar_texto(it.get("situacaoCompraItemNome")),
                "item_atualizado_pncp": it.get("dataAtualizacao"),
                "resultados": len(resultados),
                "resultado_indisponivel": bool(it.get("temResultado")) and not resultados,
                "titulo": f"PNCP {a}/{s} item {num} · {desc[:120]}",
                "link": f"https://pncp.gov.br/app/editais/{CNPJ_PREFEITURA}/{a}/{s}",
            }
            if len(resultados) > 1:
                d["resultados_detalhe"] = [{
                    "fornecedor": limpar_texto(x.get("nomeRazaoSocialFornecedor")),
                    "quantidade": x.get("quantidadeHomologada"),
                    "valor_unitario_homologado": x.get("valorUnitarioHomologado"),
                    "valor_total_homologado": x.get("valorTotalHomologado"),
                    "sequencial_resultado": x.get("sequencialResultado"),
                } for x in resultados]
            itens.append((f"{a}-{s}-{num}", d))
        return sem_repetidas(sorted(itens, key=lambda x: x[0]), "item")
