"""Testes das correções de lacunas: datas inválidas, limite de pedidos, IEG-M por exercício,
fontes estendidas aos municípios vizinhos, carga de fontes novas e guia de navegação do site."""
import datetime as dt
import io
import json
import sqlite3
import unittest
import urllib.error
from unittest import mock

from acervo import banco, coletar, novas_fontes, servidor
from acervo.fontes import FONTES, VIZINHOS, Regiao
from acervo.novas_fontes import LegislacaoMunicipal, LicitacoesItai, data_plausivel, espera_limite
from acervo.regiao import FORA_DA_COMPARACAO, comparacao
from acervo import fontes
from acervo.taquarituba_fontes import IBGEEconomiaAgro, MDSProtecaoSocial, PrefeituraConcursos, TCEIegm

HOJE = dt.date(2026, 12, 16)
# As fontes do SINISA consultam a página do Ministério para descobrir edições a partir de 2026.
# Os testes de escopos regionais usam uma data anterior para não depender de rede.
SEM_REDE = dt.date(2025, 12, 16)


def _db(teste):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(banco.ESQUEMA)
    teste.addCleanup(con.close)
    return con


def _add(con, fonte, chave, dados):
    texto = json.dumps(dados, ensure_ascii=False, sort_keys=True)
    h = banco.sha256(texto)
    con.execute("INSERT OR IGNORE INTO versoes(hash, dados) VALUES (?, ?)", (h, texto))
    con.execute(
        "INSERT INTO registros(fonte, chave, escopo, hash, data, valor, orgao, pessoa, titulo, busca, "
        "primeira_execucao, ultima_execucao, alterado_em, removido) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (fonte, chave, "x", h, dados.get("data"), dados.get("valor"), None, None, dados.get("titulo"), "", 1, 1, "2026-01-01"))


def _iegm(linhas):
    colunas = ["exercicio_ref", "ano_apuracao", "codigo_municipio", "nome", "iegm", "iplanejamento",
               "ifiscal", "ieduc", "isaude", "iamb", "icidade", "igov"]
    return json.dumps({"metadata": [{"colName": c} for c in colunas], "resultset": linhas}).encode("utf-8")


class TestDatas(unittest.TestCase):
    def test_data_plausivel(self):
        self.assertEqual(data_plausivel("2025-05-23T09:00:00", hoje=HOJE), "2025-05-23")
        self.assertEqual(data_plausivel("2027-01-15", hoje=HOJE), "2027-01-15")   # sessão já marcada
        self.assertIsNone(data_plausivel("2028-01-01", hoje=HOJE))
        self.assertIsNone(data_plausivel("0000-00-00", hoje=HOJE))
        self.assertIsNone(data_plausivel("1019-07-02", hoje=HOJE))
        self.assertIsNone(data_plausivel("2025-02-30", hoje=HOJE))
        self.assertIsNone(data_plausivel(None, "", "23/05/2025", hoje=HOJE))
        self.assertEqual(data_plausivel("2202-11-03", "2022-11-01", hoje=HOJE), "2022-11-01")
        self.assertEqual(data_plausivel("1948-03-10", hoje=HOJE), "1948-03-10")   # lei antiga é legítima

    def test_licitacao_usa_a_proxima_data_valida(self):
        bruto = json.dumps([{"id": 7, "ano": 2022, "numero": 3, "processo": 9, "categoria": "Pregão",
                             "objeto": "Merenda", "data_abertura": "2202-11-03T09:00:00",
                             "data_cadastro": "2022-10-20T10:00:00"}]).encode("utf-8")
        d = dict(LicitacoesItai().limpar("2022", bruto))["lic-7"]
        self.assertEqual(d["data"], "2022-10-20")
        self.assertEqual(d["data_invalida_na_origem"], "2202-11-03")
        self.assertEqual(d["municipio_ibge"], "3521804")

    def test_legislacao_sem_data_valida_fica_sem_data(self):
        bruto = json.dumps([{"id": 1, "categoria": "Lei", "numero": 10, "ano": 1960, "data": "0000-00-00"},
                            {"id": 2, "categoria": "Lei", "numero": 11, "ano": 2025, "data": "2025-03-01"}]).encode("utf-8")
        itens = dict(LegislacaoMunicipal().limpar("2025", bruto))
        self.assertIsNone(itens["leg-1"]["data"])
        self.assertEqual(itens["leg-1"]["data_invalida_na_origem"], "0000-00-00")
        self.assertEqual(itens["leg-2"]["data"], "2025-03-01")
        self.assertNotIn("data_invalida_na_origem", itens["leg-2"])

    def test_concurso_com_ano_digitado_errado(self):
        bruto = json.dumps([{"id": 5, "categoria": "Concurso", "numero": 1, "ano": 2019,
                             "data_abertura": "1019-07-02T00:00:00", "data_cadastro": "2019-06-01T00:00:00"}]).encode("utf-8")
        d = dict(PrefeituraConcursos().limpar("2019", bruto))["2019-conc-5"]
        self.assertEqual(d["data"], "2019-06-01")
        self.assertEqual(d["data_invalida_na_origem"], "1019-07-02")


class TestLimiteDePedidos(unittest.TestCase):
    def test_espera_limite(self):
        self.assertEqual(espera_limite("7", 0), 7)
        self.assertEqual(espera_limite("900", 0), 120)
        self.assertEqual(espera_limite(None, 0), 20)
        self.assertEqual(espera_limite("Wed, 21 Oct 2026 07:28:00 GMT", 2), 60)
        self.assertEqual(espera_limite(None, 50), 120)

    def test_429_espera_o_retry_after_e_tenta_de_novo(self):
        class Resposta(io.BytesIO):
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        erro = urllib.error.HTTPError("http://x", 429, "Too Many Requests", {"Retry-After": "40"}, None)
        with mock.patch.object(novas_fontes.urllib.request, "urlopen", side_effect=[erro, Resposta(b"ok")]), \
                mock.patch.object(novas_fontes.time, "sleep") as dormir:
            self.assertEqual(novas_fontes.baixar_url("http://x"), b"ok")
        dormir.assert_called_once_with(40)

    def test_erro_comum_mantem_a_espera_curta_e_desiste(self):
        erro = urllib.error.HTTPError("http://x", 500, "Erro", {}, None)
        with mock.patch.object(novas_fontes.urllib.request, "urlopen", side_effect=erro), \
                mock.patch.object(novas_fontes.time, "sleep") as dormir:
            with self.assertRaises(RuntimeError):
                novas_fontes.baixar_url("http://x", tentativas=3)
        self.assertEqual([c.args[0] for c in dormir.call_args_list], [3, 6])


class TestDisjuntor(unittest.TestCase):
    def setUp(self):
        novas_fontes.liberar_hosts()
        self.addCleanup(novas_fontes.liberar_hosts)

    def test_uma_implementacao_so(self):
        self.assertIs(fontes.baixar_url, novas_fontes.baixar_url)

    def test_host_que_esgotou_429_passa_a_falhar_rapido(self):
        erro = urllib.error.HTTPError("http://a.gov/x", 429, "Too Many", {}, None)
        with mock.patch.object(novas_fontes.urllib.request, "urlopen", side_effect=erro) as abrir, \
                mock.patch.object(novas_fontes.time, "sleep") as dormir:
            with self.assertRaises(RuntimeError):
                novas_fontes.baixar_url("http://a.gov/x", tentativas=3)
            self.assertEqual([c.args[0] for c in dormir.call_args_list], [20, 40])
            self.assertEqual(abrir.call_count, 3)
            with self.assertRaises(RuntimeError):                 # mesmo host: uma tentativa, sem espera
                novas_fontes.baixar_url("http://a.gov/y", tentativas=5)
            self.assertEqual(abrir.call_count, 4)
            self.assertEqual(dormir.call_count, 2)
            with self.assertRaises(RuntimeError):                 # outro host: todas as tentativas
                novas_fontes.baixar_url("http://b.gov/y", tentativas=2)
            self.assertEqual(abrir.call_count, 6)
            novas_fontes.liberar_hosts()                          # fonte seguinte recomeça do zero
            with self.assertRaises(RuntimeError):
                novas_fontes.baixar_url("http://a.gov/z", tentativas=2)
            self.assertEqual(abrir.call_count, 8)

    def test_sucesso_devolve_as_tentativas_ao_host(self):
        class Resposta(io.BytesIO):
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        e503 = urllib.error.HTTPError("http://a.gov/x", 503, "Fora", {}, None)
        e500 = urllib.error.HTTPError("http://a.gov/x", 500, "Erro", {}, None)
        with mock.patch.object(novas_fontes.urllib.request, "urlopen",
                               side_effect=[e503, e503, Resposta(b"ok"), e500, Resposta(b"de novo")]) as abrir, \
                mock.patch.object(novas_fontes.time, "sleep") as dormir:
            with self.assertRaises(RuntimeError):
                novas_fontes.baixar_url("http://a.gov/x", tentativas=2)
            self.assertEqual([c.args[0] for c in dormir.call_args_list], [3])      # 503 mantém a espera curta
            self.assertEqual(novas_fontes.baixar_url("http://a.gov/y"), b"ok")       # tentativa única, deu certo
            self.assertEqual(novas_fontes.baixar_url("http://a.gov/z"), b"de novo")  # voltou a insistir após erro
        self.assertEqual(abrir.call_count, 5)

    def test_erro_500_nao_liga_o_disjuntor(self):
        erro = urllib.error.HTTPError("http://a.gov/x", 500, "Erro", {}, None)
        with mock.patch.object(novas_fontes.urllib.request, "urlopen", side_effect=erro) as abrir, \
                mock.patch.object(novas_fontes.time, "sleep"):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    novas_fontes.baixar_url("http://a.gov/x", tentativas=2)
        self.assertEqual(abrir.call_count, 4)


class TestIegm(unittest.TestCase):
    def test_escopos(self):
        self.assertEqual(TCEIegm().escopos_padrao(HOJE), ["2023", "2024", "2025"])
        self.assertEqual(TCEIegm().escopos_padrao(HOJE, 2021), [str(a) for a in range(2014, 2026)])
        self.assertIn("parampExercicio_mapa=2024&", TCEIegm().url("2024"))

    def test_exercicio_vazio(self):
        hoje = dt.date.today().year
        self.assertEqual(TCEIegm().limpar(str(hoje - 1), _iegm([])), [])
        with self.assertRaises(ValueError):
            TCEIegm().limpar("2015", _iegm([]))

    def test_recusa_resposta_estranha(self):
        linha = [2024, 2025, 3553807, "Taquarituba", "C+", "C", "B", "B", "B", "C", "C", "C+"]
        with self.assertRaises(ValueError):       # município ausente
            TCEIegm().limpar("2024", _iegm([[2024, 2025, 3521804, "Itaí", "C", "C", "C", "C", "C", "C", "C", "C"]]))
        with self.assertRaises(ValueError):       # exercício diferente do pedido
            TCEIegm().limpar("2023", _iegm([linha]))
        with self.assertRaises(ValueError):       # faixa que não existe
            TCEIegm().limpar("2024", _iegm([linha[:4] + ["Z"] + linha[5:]]))
        with self.assertRaises(ValueError):       # página HTML ou JSON de outro formato
            TCEIegm().limpar("2024", b'{"metadata": [], "resultset": []}')


class TestVizinhos(unittest.TestCase):
    def test_referencias_com_base_comum(self):
        con = _db(self)
        self.assertIsNone(comparacao(con, "2025")["referencias"])
        for cod, pop in zip(("3553807", *VIZINHOS), (20000, 10000, 19000, 20000)):
            for origem, ano, k, v, unidade in [
                ("ibge_cidade", 2024, "estimativa", pop, ""),
                ("ibge_cidade", 2025, "estimativa", pop, ""),
                ("ibge_economia", 2024, "pam_v215_0", 0, "Mil Reais"),
                ("ibge_economia", 2024, "cempre_2022_v707", pop / 5, "Pessoas"),
                ("ibge_domicilios", 2022, "agua_72144", 90, ""),
                ("ibge_domicilios", 2022, "agua_72129", 100, ""),
                ("ibge_domicilios", 2022, "lixo_2520", 80, ""),
                ("ibge_domicilios", 2022, "lixo_10972", 100, ""),
                ("ibge_esgoto", 2022, "46290", 70, ""),
                ("ibge_esgoto", 2022, "46292", 100, "")]:
                _add(con, origem if cod == "3553807" else "regiao", f"{cod}-{k}-{ano}",
                     dict(data=f"{ano}-01-01", ano=ano, municipio_ibge=cod, origem=origem,
                          indicador=k, medida=v, unidade=unidade))
        d = comparacao(con, "2025")
        ref = d["referencias"]
        self.assertEqual(ref, comparacao(con, "2024")["referencias"])
        self.assertEqual((ref["ano"], ref["censo"]), ("2024", "2022"))
        self.assertEqual(ref["selecionadas"], ["3553005", "3515400"])
        self.assertEqual(ref["distancias"][0]["distancia"], 0)
        self.assertAlmostEqual(ref["distancias"][2]["distancia"], 0.5 / 3)
        self.assertEqual(len(d["municipios"]), 4)
        self.assertIn("Taguaí e Fartura", servidor.html_comparacao(d))
        con.execute("UPDATE registros SET removido=1 WHERE chave='3515400-46292-2022'")
        self.assertIsNone(comparacao(con, "2025")["referencias"])

    def test_rotina_regional_so_comparativos(self):
        from acervo.coletar import escopos_comparativos
        fonte = Regiao()
        lista = escopos_comparativos(fonte, fonte.escopos_padrao(SEM_REDE, 2022))
        self.assertIn("consultas", lista)
        self.assertIn("3521804-pop-pib", lista)
        for e in lista:
            if e != "consultas":
                self.assertNotIn(fonte.origem(e)[0].id, FORA_DA_COMPARACAO)

    def test_escopos_regionais_novos(self):
        r = Regiao()
        escopos = r.escopos_padrao(SEM_REDE, 2022)
        for tipo in ("iegm", "drenagem", "pnate", "mds", "demografia", "economia"):
            for cod in VIZINHOS:
                self.assertTrue(any(e.startswith(f"{cod}-{tipo}-") for e in escopos), (cod, tipo))
        self.assertEqual(len(escopos), len(set(escopos)))
        for e in escopos:                         # todo escopo precisa ser resolvido de volta
            if e != "consultas":
                fonte, periodo = r.origem(e)
                self.assertIn(fonte.ibge, VIZINHOS)
                self.assertTrue(periodo)

    def test_consulta_usa_o_codigo_do_vizinho(self):
        fonte, periodo = Regiao().origem("3521804-economia-cempre_2022")
        self.assertEqual(periodo, "cempre_2022")
        self.assertIn("N6[3521804]", fonte.url(periodo))
        self.assertNotIn("3553807", fonte.url(periodo))
        fonte, _ = Regiao().origem("3515400-demografia-cor_raca")
        self.assertIn("N6[3515400]", fonte.url("cor_raca"))
        self.assertIn("N6[3553807]", IBGEEconomiaAgro().url("pam"))

    def test_registro_regional_leva_municipio_e_origem(self):
        bruto = _iegm([[2024, 2025, 3521804, "Itaí", "C+", "C+", "B", "C+", "C+", "C+", "C", "A"],
                       [2024, 2025, 3553807, "Taquarituba", "C+", "C", "B", "B", "B", "C", "C", "C+"]])
        itens = dict(Regiao().limpar("3521804-iegm-2024", bruto))
        d = itens["3521804-iegm-2024-2024-iGov"]
        self.assertEqual((d["municipio_ibge"], d["municipio"], d["origem"], d["conceito"]),
                         ("3521804", "Itaí", "tce_iegm", "A"))
        self.assertTrue(d["titulo"].startswith("Itaí · "))
        # Exercício anterior a 2022 não entra no grupo regional.
        antigo = _iegm([[2019, 2020, 3521804, "Itaí", "C", "C", "C", "C", "C", "C", "C", "C"]])
        self.assertEqual(Regiao().limpar("3521804-iegm-2019", antigo), [])

    def test_tipos_regionais_antigos_pedem_exatamente_o_de_antes(self):
        novos = {"iegm", "drenagem", "pnate", "mds", "demografia", "economia"}
        for desde in (None, 2021, 2022):
            escopos = set(Regiao().escopos_padrao(SEM_REDE, desde))
            for tipo, classe in Regiao.tipos.items():
                if tipo in novos:
                    continue
                periodos = ["estimativa", "censo", "pib"] if tipo == "pop" else classe().escopos_padrao(SEM_REDE, desde)
                for cod in VIZINHOS:
                    for p in periodos:
                        self.assertIn(f"{cod}-{tipo}-{p}", escopos)
        self.assertIn("3521804-escola-13", escopos)     # código de pesquisa do IBGE, não é ano
        self.assertIn("3553005-escola-40", escopos)
        self.assertIn("consultas", escopos)

    def test_escopos_regionais_sem_uso_nao_sao_pedidos(self):
        escopos = Regiao().escopos_padrao(SEM_REDE, 2021)
        self.assertFalse([e for e in escopos if "-iegm-20" in e and int(e[-4:]) < 2022])
        self.assertIn("3521804-iegm-2022", escopos)
        self.assertFalse([e for e in escopos if e.endswith("-economia-cempre") or e.endswith("-mds-equipamentos")])
        self.assertIn("3521804-economia-cempre_2022", escopos)
        self.assertIn("3521804-mds-2022", escopos)
        self.assertIn("equipamentos", MDSProtecaoSocial().escopos_padrao(HOJE))   # Taquarituba continua com a lista

    def test_valor_em_reais_do_vizinho_nao_entra_em_somas(self):
        bruto = json.dumps({"response": {"docs": [{
            "anomes_s": "202401", "bpc_val_f": 183456.7, "bpc_ben_i": 130,
            "qtd_familias_beneficiarias_bolsa_familia_i": 100, "pbf_vlr_medio_benef_f": 600.0}]}}).encode("utf-8")
        itens = dict(Regiao().limpar("3521804-mds-2024", bruto))
        self.assertEqual(len(itens), 5)
        self.assertTrue(all(d["valor"] is None for d in itens.values()))
        bpc = itens["3521804-mds-2024-202401-bpc_valor"]
        self.assertEqual((bpc["valor_origem"], bpc["medida"], bpc["origem"]), (183456.7, 183456.7, "mds_protecao"))
        self.assertEqual(itens["3521804-mds-2024-202401-pbf_repasse_estimado"]["valor_origem"], 60000.0)
        self.assertNotIn("valor_origem", itens["3521804-mds-2024-202401-bpc_total"])
        # Em Taquarituba o mesmo dado continua com valor.
        self.assertEqual(dict(MDSProtecaoSocial().limpar("2024", bruto))["202401-bpc_valor"]["valor"], 183456.7)

    def test_pnate_regional_guarda_so_o_total(self):
        html_ob = ("<table><tr><td>05/MAR/2024</td><td>800123</td><td>1.000,50</td><td>001</td><td>X</td></tr>"
                   "<tr><td>05/ABR/2024</td><td>800124</td><td>2.000,00</td><td>002</td><td>X</td></tr></table>").encode("latin-1")
        itens = dict(Regiao().limpar("3515400-pnate-2024", html_ob))
        self.assertEqual(list(itens), ["3515400-pnate-2024-2024-pnate_total"])
        self.assertEqual(itens["3515400-pnate-2024-2024-pnate_total"]["medida"], 3000.5)
        self.assertEqual(len(FONTES["fnde_pnate"].limpar("2024", html_ob)), 3)

    def test_serie_nova_do_cempre_fica_separada(self):
        bruto = json.dumps([{"id": "706", "variavel": "Número de unidades locais", "unidade": "Unidades",
                             "resultados": [{"classificacoes": [], "series": [
                                 {"localidade": {"id": "3553807"}, "serie": {"2022": "2536", "2023": "..."}}]}]}]).encode("utf-8")
        itens = dict(IBGEEconomiaAgro().limpar("cempre_2022", bruto))
        self.assertEqual(list(itens), ["2022-cempre_2022_v706"])
        self.assertEqual(itens["2022-cempre_2022_v706"]["medida"], 2536)
        self.assertIn("série desde 2022", itens["2022-cempre_2022_v706"]["conta"])
        antigo = dict(IBGEEconomiaAgro().limpar("cempre", bruto))
        self.assertEqual(antigo["2022-cempre_v706"]["conta"], "Número de unidades locais")

    def test_perfil_economico_regional(self):
        con = _db(self)
        for k, n, u in [("estimativa", 20000, "Pessoas"), ("pam_v215_0", 40000, "Mil Reais"),
                        ("cempre_2022_v707", 6000, "Pessoas")]:
            _add(con, "ibge_cidade" if k == "estimativa" else "ibge_economia", k,
                 {"data": "2024-01-01", "ano": 2024, "indicador": k, "medida": n, "unidade": u})
        cidades = comparacao(con, "2024")["municipios"]
        self.assertEqual(cidades[0]["indicadores"]["lavouras_hab"], 2000)
        self.assertEqual(cidades[0]["indicadores"]["ocupados_mil"], 300)
        self.assertIsNone(cidades[1]["indicadores"]["ocupados_mil"])

    def test_comparacao_ignora_origens_fora_dela(self):
        con = _db(self)
        base = {"data": "2024-12-31", "ano": 2024, "municipio_ibge": "3521804", "municipio": "Itaí", "valor": None}
        _add(con, "regiao", "3521804-dca-2024-2024-saude", {**base, "origem": "tesouro_dca", "indicador": "saude", "medida": 10.0})
        _add(con, "regiao", "3521804-iegm-2024-2024-iSaude", {**base, "origem": "tce_iegm", "indicador": "iSaude", "medida": 2})
        _add(con, "regiao", "3521804-drenagem-2024-2024-IES0001", {**base, "origem": "sinisa_drenagem", "indicador": "IES0001", "medida": 99.0})
        itai = next(m for m in comparacao(con, "2024")["municipios"] if m["municipio_ibge"] == "3521804")
        self.assertEqual(itai["valores_origem"], {"saude": 10.0})
        self.assertIsNone(itai["indicadores"]["IES0001"])
        self.assertEqual(FORA_DA_COMPARACAO & {f.id for f in Regiao.tipos.values()}, FORA_DA_COMPARACAO)


class TestFontesNovas(unittest.TestCase):
    def test_so_carrega_fonte_que_nunca_concluiu(self):
        con = _db(self)
        for fonte, status in (("tce_despesas", "ok"), ("pncp_licitacoes", "parcial"), ("ibge_cidade", "erro"),
                              ("tce_receitas", "alerta")):
            con.execute("INSERT INTO execucoes(fonte, escopos, inicio, fim, status, hash_eventos, hash_anterior, hash) "
                        "VALUES (?, '[]', '', '', ?, '', '', '')", (fonte, status))
        ids = ["tce_despesas", "pncp_licitacoes", "ibge_cidade", "tce_receitas", "mds_protecao"]
        self.assertEqual(coletar.fontes_sem_coleta(con, ids), ["ibge_cidade", "mds_protecao"])


class TestPendentes(unittest.TestCase):
    def _exec(self, con, fonte, escopos, status, mensagem=None):
        con.execute("INSERT INTO execucoes(fonte, escopos, inicio, fim, status, mensagem, hash_eventos, hash_anterior, hash) "
                    "VALUES (?, ?, '', '', ?, ?, '', '', '')", (fonte, json.dumps(escopos), status, mensagem))

    def test_periodo_que_falhou_e_nao_voltou_fica_pendente(self):
        con = _db(self)
        # Como em produção: a carga histórica perdeu 2022 e 2024 por limite de pedidos e a rotina só refaz 2026.
        self._exec(con, "pncp_licitacoes", ["2021", "2022", "2023", "2024", "2025", "2026"], "parcial",
                   "2022: falha ao baixar (HTTP 429 em https://pncp.gov.br/x)\n2024: falha ao baixar (HTTP 429 em https://pncp.gov.br/y)")
        self._exec(con, "pncp_licitacoes", ["2026"], "ok")
        self._exec(con, "tce_despesas", ["2022"], "erro", "2022: falha ao baixar (x)")
        self.assertEqual(coletar.escopos_pendentes(con, "pncp_licitacoes"), ["2022", "2024"])
        self._exec(con, "pncp_licitacoes", ["2022", "2024"], "parcial", "2024: falha ao baixar (HTTP 429)")
        self.assertEqual(coletar.escopos_pendentes(con, "pncp_licitacoes"), ["2024"])
        self._exec(con, "pncp_licitacoes", ["2024"], "erro", "2024: falha ao baixar (HTTP 429)")
        self.assertEqual(coletar.escopos_pendentes(con, "pncp_licitacoes"), [])     # 3 falhas: para de insistir
        self._exec(con, "pncp_licitacoes", ["2024"], "ok")
        self.assertEqual(coletar.escopos_pendentes(con, "pncp_licitacoes"), [])

    def test_aviso_de_remocao_nao_e_falha_de_download(self):
        con = _db(self)
        self._exec(con, "tce_despesas", ["2026-01", "2026-02"], "alerta",
                   "2026-01: 40 de 50 itens não vieram da origem; remoção não aplicada por segurança (pode ser falha temporária)")
        self.assertEqual(coletar.escopos_pendentes(con, "tce_despesas"), [])


class TestNavegacao(unittest.TestCase):
    def test_grupos_e_guia_apontam_para_o_que_existe(self):
        agrupadas = [i for _, _, ids in servidor.GRUPOS for i in ids]
        self.assertEqual(len(agrupadas), len(set(agrupadas)))
        self.assertEqual(set(agrupadas), set(FONTES))
        self.assertEqual(len({a for a, _, _ in servidor.GRUPOS}), len(servidor.GRUPOS))

    def test_inicio_llms_e_sitemap(self):
        con = _db(self)
        h = servidor.html_inicio(con, {}, "https://exemplo.org")
        for trecho in ("id='como-navegar'", "id='colecoes'", "/llms.txt", servidor.REPO,
                       'aria-current="page"', "application/ld+json", "0 de %d" % len(FONTES)):
            self.assertIn(trecho, h)
        head, body = h.split("</head>")
        self.assertIn("/llms.txt", head)
        self.assertNotIn("agentes de IA", body)
        self.assertNotIn("/llms.txt", body)
        self.assertIn("<details id='colecoes'>", body)
        ld = json.loads(h.split('<script type="application/ld+json">')[1].split("</script>")[0])
        self.assertEqual(ld["@type"], "DataCatalog")
        self.assertEqual(ld["dataset"], [])
        t = servidor.llms_txt("https://exemplo.org")
        self.assertIn(servidor.REPO, t)
        for u, api, _, _ in servidor.GUIA:
            self.assertIn(f"- {u} = {api} :", t)
        for f in FONTES:
            self.assertIn(f"- {f}:", t)
        x = servidor.sitemap_xml(con, "https://exemplo.org")
        self.assertIn("<loc>https://exemplo.org/painel</loc>", x)
        self.assertIn("Sitemap: https://exemplo.org/sitemap.xml", servidor.robots_txt("https://exemplo.org"))

    def test_menu_marca_so_a_secao_atual(self):
        self.assertEqual(servidor.pagina("Buscar", "").count('aria-current="page"'), 1)
        self.assertIn('<a href="/busca" aria-current="page">', servidor.pagina("Buscar", ""))
        self.assertEqual(servidor.pagina("Erro", "").count('aria-current="page"'), 0)
        p = servidor.pagina("Coleta #3", "", secao="/atualizacoes", trilha=[("/", "Início")])
        self.assertIn('<a href="/atualizacoes" aria-current="page">', p)
        self.assertIn('class="trilha"', p)


if __name__ == "__main__":
    unittest.main()
