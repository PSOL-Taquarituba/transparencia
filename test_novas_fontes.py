import html
import json
import re
import urllib.parse
import sqlite3
import unittest
from unittest.mock import patch

from acervo.compras import compras
from acervo.indicadores import indicadores
from acervo.novas_fontes import (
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
from acervo.painel import painel
from acervo.regiao import comparacao
from acervo.servicos import Escola
from acervo.servidor import api_indice, html_comparacao, html_compras, html_servicos, html_temas, llms_txt
from acervo.temas import temas


class TestColetaHTTP(unittest.TestCase):
    @patch("acervo.novas_fontes.urllib.request.urlopen")
    def test_pncp_404_nao_equivale_a_consulta_vazia(self, abrir):
        from urllib.error import HTTPError
        from acervo.novas_fontes import baixar_url, paginar_pncp
        abrir.side_effect = HTTPError("https://example.org", 404, "Not found", {}, None)
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            paginar_pncp("contratacoes/publicacao", {"codigoModalidadeContratacao": 1})
        abrir.assert_called_once()
        self.assertIsNone(baixar_url("https://example.org"))
        abrir.side_effect = None
        abrir.return_value.__enter__.return_value.status = 204
        self.assertEqual(paginar_pncp("contratos", {}), [])

    @patch("acervo.novas_fontes.baixar_url")
    def test_proxima_pagina_municipal(self, baixar):
        fonte = DiarioOficialItai()
        baixar.side_effect = [
            b'{"dados":[1],"total":2,"proximo":"https://example.org/?ano=2026&%24start_index=1"}',
            b'{"dados":[2],"start_index":1,"total":2,"proximo":null}',
        ]
        self.assertEqual(json.loads(fonte.baixar("2026")), [1, 2])
        url, params = baixar.call_args.args
        self.assertEqual(url, fonte.base_url + "/api/dados-abertos/dados")
        self.assertEqual(params["$start_index"], 1)

    @patch("acervo.novas_fontes.baixar_url")
    def test_pncp_pagina_repetida_ou_ausente(self, baixar):
        from acervo.novas_fontes import paginar_pncp
        primeira = b'{"data":[{"numeroControlePNCPAta":"A"}],"totalRegistros":2,"paginasRestantes":1}'
        for fim in (None, b"", b"{}", b'{"data":[{"numeroControlePNCPAta":"A"}],"paginasRestantes":0}'):
            baixar.side_effect = [primeira, fim]
            with self.subTest(fim=fim), self.assertRaises(ValueError):
                paginar_pncp("atas", {})

    @patch("acervo.novas_fontes.baixar_url")
    def test_pncp_sobreposicao_parcial(self, baixar):
        from acervo.novas_fontes import paginar_pncp
        def pagina(n, *ids):
            return json.dumps(dict(numeroPagina=n, totalRegistros=4, paginasRestantes=2-n,
                                   data=[{"numeroControlePNCP": i} for i in ids])).encode()
        primeira = pagina(1, "A", "B")
        for fim, erro in [(pagina(2, "B", "C"), "controle repetido"),
                          (pagina(2, "C", ""), "registro sem"),
                          (pagina(1, "C", "D"), "diferente da solicitada")]:
            baixar.side_effect = [primeira, fim]
            with self.subTest(erro=erro), self.assertRaisesRegex(ValueError, erro):
                paginar_pncp("contratos", {})
        baixar.side_effect = [primeira, pagina(2, "C", "D")]
        self.assertEqual(len(paginar_pncp("contratos", {})), 4)

    @patch("acervo.novas_fontes.time.sleep")
    @patch("acervo.novas_fontes.urllib.request.urlopen")
    def test_transferencia_interrompida(self, abrir, esperar):
        from http.client import IncompleteRead
        from acervo.novas_fontes import baixar_url
        resposta = abrir.return_value.__enter__.return_value
        resposta.status = 200
        resposta.read.side_effect = [IncompleteRead(b"parcial"), b"completo"]
        self.assertEqual(baixar_url("https://example.org", tentativas=2), b"completo")
        esperar.assert_called_once()

    @patch("acervo.novas_fontes.baixar_url")
    def test_pncp_https(self, baixar):
        from acervo.fontes import PNCPContratos
        baixar.return_value = None
        PNCPContratos().baixar("2026")
        PNCPAtas().baixar("2026")
        PNCPAditivos._termos_contrato({"anoContrato": 2026, "sequencialContrato": 1})
        self.assertEqual(baixar.call_count, 3)
        for chamada in baixar.call_args_list:
            self.assertTrue(chamada.args[0].startswith("https://www.pncp.gov.br/api/"))

    @patch("acervo.novas_fontes.baixar_url")
    def test_diario_incompleto(self, baixar):
        pagina = b'{"dados":[{"id":1}],"proximo":1,"total":2}'
        for fim in (None, b"", b"{}", pagina, b'{"dados":[],"total":2}'):
            with self.subTest(fim=fim), self.assertRaises(ValueError):
                baixar.side_effect = [pagina, fim]
                DiarioOficialItai().baixar("2026")
        baixar.side_effect = [b'{"dados":[],"total":0}']
        self.assertEqual(DiarioOficialItai().baixar("2026"), b"[]")


def _db_memoria():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE registros(
            id INTEGER PRIMARY KEY,
            fonte TEXT,
            chave TEXT,
            escopo TEXT,
            hash TEXT,
            data TEXT,
            valor REAL,
            orgao TEXT,
            pessoa TEXT,
            titulo TEXT,
            removido INTEGER DEFAULT 0
        );
        CREATE TABLE versoes(hash TEXT PRIMARY KEY, dados TEXT);
    """)
    return con


def _add(con, fonte, chave, escopo, dados):
    h = f"{fonte}:{chave}"
    con.execute("INSERT OR REPLACE INTO versoes VALUES (?, ?)", (h, json.dumps(dados, ensure_ascii=False)))
    con.execute(
        "INSERT INTO registros(fonte, chave, escopo, hash, data, valor, orgao, pessoa, titulo, removido) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
        (fonte, chave, escopo, h, dados.get("data"), dados.get("valor"),
         dados.get("orgao"), dados.get("pessoa"), dados.get("titulo")),
    )


class TestNovasFontes(unittest.TestCase):
    def test_ipca(self):
        serie_2024 = {f"2024{m:02d}": "100.0" for m in range(1, 13)}
        serie_2025 = {f"2025{m:02d}": "105.0" for m in range(1, 13)}
        serie_2026 = {"202601": "106.0", "202602": "-"}
        bruto = json.dumps([{
            "id": "2266",
            "resultados": [{"series": [{"localidade": {"id": "1"}, "serie": {**serie_2024, **serie_2025, **serie_2026}}]}],
        }]).encode("utf-8")
        itens = dict(IBGEIpca().limpar("serie", bruto))
        self.assertEqual(itens["media-2024"]["medida"], 100.0)
        self.assertEqual(itens["media-2025"]["medida"], 105.0)
        self.assertNotIn("media-2026", itens)
        self.assertEqual(itens["mes-202601"]["medida"], 106.0)

    def test_tesouro_fiscal(self):
        bruto = json.dumps({
            "exercicio": 2025, "ibge": "3553807", "encerrado": True,
            "rgf_periodo": "3Q", "rreo_periodo": "6B",
            "rgf_01": [
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 01", "cod_conta": "ReceitaCorrenteLiquidaLimiteLegal", "coluna": "Valor", "valor": 159000000},
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 01", "cod_conta": "ReceitaCorrenteLiquidaAjustada", "coluna": "Valor", "valor": 156500000},
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 01", "cod_conta": "DespesaComPessoalTotal", "coluna": "Valor", "valor": 58800000},
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 01", "cod_conta": "DespesaComPessoalTotal", "coluna": "% sobre a RCL Ajustada", "valor": 37.57},
            ],
            "rgf_02": [
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 02", "cod_conta": "DividaConsolidadaLiquida", "coluna": "Até o 3º Quadrimestre", "valor": 8000000},
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 02", "cod_conta": "PercentualDaDCLSobreARCL", "coluna": "Até o 3º Quadrimestre", "valor": 5.11},
                {"cod_ibge": 3553807, "anexo": "RGF-Anexo 02", "cod_conta": "DividaConsolidadaLiquida", "coluna": "Até o 1º Quadrimestre", "valor": -999},
            ],
            "rreo_01": [
                {"cod_ibge": 3553807, "anexo": "RREO-Anexo 01", "cod_conta": "TotalDespesas", "coluna": "DOTAÇÃO INICIAL (d)", "valor": 160980000},
                {"cod_ibge": 3553807, "anexo": "RREO-Anexo 01", "cod_conta": "TotalDespesas", "coluna": "DESPESAS EMPENHADAS ATÉ O BIMESTRE (f)", "valor": 181075000},
                {"cod_ibge": 3553807, "anexo": "RREO-Anexo 01", "cod_conta": "Deficit", "coluna": "Até o Bimestre (c)", "valor": 500000},
            ],
        }).encode("utf-8")
        itens = dict(TesouroFiscal().limpar("2025", bruto))
        self.assertEqual(itens["2025-dtp_pct_rcl"]["medida"], 37.57)
        self.assertEqual(itens["2025-divida_consolidada_liquida"]["medida"], 8000000.0)
        self.assertEqual(itens["2025-rreo_resultado_orcamentario"]["medida"], -500000.0)
        with self.assertRaises(ValueError):
            TesouroFiscal().limpar("2025", json.dumps({"exercicio": 2025, "ibge": "3553807", "encerrado": True, "rgf_01": [], "rgf_02": [], "rreo_01": []}).encode())

    def test_pncp_atas_e_aditivos(self):
        atas = PNCPAtas().limpar("2025", json.dumps([{
            "numeroControlePNCPAta": "46634218000107-1-000010/2025-000001",
            "numeroControlePNCPCompra": "46634218000107-1-000010/2025",
            "numeroAtaRegistroPreco": "001", "anoAta": 2025,
            "dataAssinatura": "2025-03-01", "vigenciaInicio": "2025-03-01", "vigenciaFim": "2026-03-01",
            "cancelado": False, "objetoContratacao": "Aquisição de medicamentos",
        }]).encode("utf-8"))
        self.assertEqual(len(atas), 1)
        self.assertEqual(atas[0][1]["numero_ata"], "001")

        aditivos = PNCPAditivos().limpar("2025", json.dumps([{
            "_contrato": "46634218000107-2-000005/2025",
            "_numero_contrato": "005/25", "_fornecedor": "EMPRESA X",
            "_fornecedor_tipo": "PJ", "_fornecedor_doc": "12345678000199",
            "_valor_inicial_contrato": 100000.0, "_ano_contrato": 2025, "_seq_contrato": 5,
            "sequencialTermoContrato": 1, "numeroTermoContrato": "01",
            "tipoTermoContratoNome": "Termo Aditivo", "dataAssinatura": "2025-06-01",
            "valorAcrescido": 30000.0, "objetoTermoContrato": "Acréscimo de quantitativo",
        }]).encode("utf-8"))
        self.assertEqual(aditivos[0][0], "46634218000107-2-000005/2025#T1")
        self.assertEqual(aditivos[0][1]["valor_acrescido"], 30000.0)

    def test_portais_municipais(self):
        bruto_do = json.dumps([{
            "id": 2208, "edicao": 2208, "tipo_edicao": "Edição Única",
            "data": "2026-12-16T09:37:42", "url_download": "https://ex/2208.pdf",
            "materias": [{
                "id": 9079, "codigo": "L-9079", "entidade": "Prefeitura",
                "categoria": "Licitação", "subcategoria": "Extratos",
                "descricao": "EXTRATO DO CONTRATO Nº 120/2026 - PREGÃO ELETRÔNICO Nº 058/2026. PROCESSO LICITATÓRIO Nº 138/2026.",
                "url_download": "https://ex/9079.pdf",
            }],
        }]).encode("utf-8")
        do_itens = DiarioOficial().limpar("2026", bruto_do)
        self.assertEqual(do_itens[0][1]["processo_ref"], "138/2026")
        self.assertEqual(do_itens[0][1]["contrato_ref"], "120/2026")
        itai_itens = DiarioOficialItai().limpar("2026", bruto_do)
        self.assertEqual(itai_itens[0][1]["municipio_ibge"], "3521804")

        lic_itens = LicitacoesMunicipais().limpar("2026", json.dumps([{
            "id": 917, "categoria": "Pregão Eletrônico", "processo": 138, "numero": 58, "ano": 2026,
            "data_abertura": "2026-08-01T09:00:00", "objeto": "Merenda escolar", "status": "Ativo",
        }]).encode("utf-8"))
        self.assertEqual(lic_itens[0][1]["processo"], "138/2026")

        leg_itens = LegislacaoMunicipal().limpar("2026", json.dumps([{
            "id": 13506, "categoria": "Leis Ordinárias", "situacao": "Ativa", "numero": 2016,
            "ano": 2026, "data": "2026-09-03T00:00:00", "descricao": "Dispõe sobre a LDO 2027",
        }]).encode("utf-8"))
        self.assertEqual(leg_itens[0][1]["numero"], 2016)

    def test_cnes_e_emendas(self):
        cnes_raw = json.dumps({
            "ibge": "3553807", "municipio": "Taquarituba", "ano": 2026,
            "estabelecimentos": [
                {"codigo_cnes": 1, "codigo_municipio": 355380, "codigo_tipo_unidade": 2,
                 "codigo_esfera_administrativa_unidade": 3, "nome_fantasia": "UBS CENTRO",
                 "estabelecimento_faz_atendimento_ambulatorial_sus": "SIM"},
                {"codigo_cnes": 2, "codigo_municipio": 355380, "codigo_tipo_unidade": 22,
                 "codigo_esfera_administrativa_unidade": 4, "nome_fantasia": "CLINICA PRIVADA",
                 "estabelecimento_faz_atendimento_ambulatorial_sus": "NAO"},
            ],
        }).encode("utf-8")
        c = CNESEstabelecimentos()
        c.detalhar = False
        ag = dict(c.limpar("atual", cnes_raw))
        self.assertEqual(ag["2026-cnes_total"]["medida"], 2)
        self.assertEqual(ag["2026-cnes_sus"]["medida"], 1)
        self.assertEqual(ag["2026-cnes_ubs"]["medida"], 1)

        em_raw = json.dumps({
            "sha256_zip": "abc",
            "meta_emendas": {"20250001": {"ano_emenda": "2025", "funcao": "Saúde", "acao": "Custeio"}},
            "por_favorecido": [{
                "Código da Emenda": "20250001", "Nome do Autor da Emenda": "DEPUTADO X",
                "Tipo de Emenda": "Individual", "Ano/Mês": "202506",
                "Código do Favorecido": "46634218000107", "Favorecido": "MUNICIPIO DE TAQUARITUBA",
                "UF Favorecido": "SP", "Município Favorecido": "TAQUARITUBA", "Valor Recebido": "250000,00",
            }],
        }).encode("utf-8")
        em = EmendasFederais().limpar("historico", em_raw)
        self.assertEqual(em[0][1]["valor"], 250000.0)
        self.assertEqual(em[0][1]["funcao"], "Saúde")

    def test_compras_cruzamento_e_alertas(self):
        con = _db_memoria()
        self.addCleanup(con.close)
        # Dispensa acima do limite (Art 75 II 2025 = 62725.59) + sem contrato + divergência + art 94 + aditivo >25%
        _add(con, "pncp_licitacoes", "C1", "2025", {
            "data": "2025-05-01", "ano": 2025, "modalidade": "Dispensa",
            "amparo_legal": "Lei 14.133/2021, Art. 75, II", "processo": "10/2025",
            "valor_estimado": 80000.0, "valor_homologado": 80000.0, "srp_registro_de_precos": False,
            "controle_pncp": "C1", "objeto": "Compra acima do teto", "titulo": "Dispensa 1/2025",
        })
        _add(con, "pncp_licitacoes", "C2", "2025", {
            "data": "2025-06-01", "ano": 2025, "modalidade": "Pregão - Eletrônico",
            "amparo_legal": "Lei 14.133/2021, Art. 28, I", "processo": "20/2025",
            "valor_estimado": 100000.0, "valor_homologado": 90000.0, "srp_registro_de_precos": False,
            "controle_pncp": "C2", "objeto": "Obra", "titulo": "Pregão 1/2025",
        })
        _add(con, "pncp_contratos", "CT2", "2025", {
            "data": "2025-05-10", "ano_contrato": 2025, "pessoa": "EMPRESA A",
            "fornecedor_tipo": "PJ", "fornecedor_documento": "11.111.111/0001-11",
            "valor_inicial": 100000.0, "valor_global": 100000.0,
            "vigencia_inicio": "2025-05-10", "vigencia_fim": "2025-05-10",
            "publicado_pncp": "2025-07-01T10:00:00", "controle_pncp": "CT2",
            "controle_compra": "C2", "titulo": "Contrato 1",
        })
        _add(con, "pncp_aditivos", "CT2#T1", "2025", {
            "data": "2025-08-01", "pessoa": "EMPRESA A", "controle_contrato": "CT2",
            "valor_acrescido": 30000.0, "valor_inicial_contrato": 100000.0,
            "objeto": "Acréscimo de itens", "titulo": "Aditivo 1",
        })
        _add(con, "tce_despesas", "TCE1", "2025-09", {
            "data": "2025-09-10", "valor": 75000.0, "evento": "Valor Pago", "orgao": "PREFEITURA MUNICIPAL DE TAQUARITUBA",
            "fornecedor_documento": "11.111.111/0001-11", "titulo": "Pago Empresa A",
        })
        _add(con, "prefeitura_licitacoes", "lic-1", "2025", {
            "data": "2025-05-25", "ano": 2025, "processo": "20/2025", "titulo": "Pregão portal",
        })

        res = compras(con, "2025")
        tipos = res["alertas_por_tipo"]
        self.assertEqual(tipos.get("dispensa_acima_limite"), 1)
        self.assertEqual(tipos.get("homologado_sem_contrato"), 1)
        self.assertEqual(tipos.get("contrato_prazo_art94"), 1)
        self.assertEqual(tipos.get("contrato_antes_publicacao_compra"), 1)
        # Início e fim no mesmo dia é vigência de um dia, não erro (review do Lead, achado 13)
        self.assertIsNone(tipos.get("vigencia_zero"))
        self.assertIsNone(tipos.get("vigencia_invertida"))
        self.assertEqual(tipos.get("aditivo_acima_25pct"), 1)
        self.assertEqual(res["fornecedores"][0]["pago_tce"], 75000.0)
        self.assertEqual(res["conciliacao_portal"]["processos_vinculados"], 1)
        pagina = html_compras(res)
        self.assertIn("EMPRESA A", pagina)
        self.assertIn('aria-label="Maiores contratados em 2025"', pagina)
        from acervo.servidor import buscar_registros
        busca = re.search(r'href="/busca\?([^"]+)"[^>]*>11\.111\.111/0001-11', pagina)
        filtros = dict(urllib.parse.parse_qsl(html.unescape(busca[1])))
        for chave, ano, orgao, cnpj in [("C", 2025, "Câmara", "11111111000111"),
                                       ("A", 2024, "Prefeitura", "11111111000111"),
                                       ("B", 2025, "Prefeitura", "22222222000122")]:
            _add(con, "tce_despesas", chave, str(ano), dict(data=f"{ano}-01-01", evento="Valor Pago",
                 valor=123, orgao=orgao, fornecedor_documento=cnpj))
        self.assertEqual(buscar_registros(con, filtros, 50)[:2], (1, 75000.0))
        with self.assertRaisesRegex(ValueError, "CNPJ"):
            buscar_registros(con, dict(filtros, cnpj="123"), 50)
        self.assertIn("/api/compras", json.dumps(api_indice("http://x")))
        self.assertIn("/api/compras", llms_txt("http://x"))

    def test_temas_ipca_real_e_regiao_expandida(self):
        con = _db_memoria()
        self.addCleanup(con.close)
        _add(con, "ibge_ipca", "media-2024", "serie", {"data": "2024-01-01", "ano": 2024, "indicador": "ipca_media_anual", "conta": "IPCA", "medida": 100.0})
        _add(con, "ibge_ipca", "media-2025", "serie", {"data": "2025-01-01", "ano": 2025, "indicador": "ipca_media_anual", "conta": "IPCA", "medida": 110.0})
        _add(con, "ibge_cidade", "pib-2025", "pib", {"data": "2025-01-01", "ano": 2025, "indicador": "pib", "conta": "PIB", "medida": 1000000})
        _add(con, "ibge_cidade", "est-2025", "estimativa", {"data": "2025-01-01", "ano": 2025, "indicador": "estimativa", "conta": "Pop", "medida": 25000})
        for a, val in [("2024", 100.0), ("2025", 110.0)]:
            _add(con, "tesouro_dca", f"{a}-pago", a, {"data": f"{a}-12-31", "ano": int(a), "indicador": "pago", "conta": "Total", "medida": val})
            _add(con, "tesouro_dca", f"{a}-saude", a, {"data": f"{a}-12-31", "ano": int(a), "indicador": "saude", "conta": "Saúde", "medida": val})
        _add(con, "tesouro_dca", "2025-tributos_proprios", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "tributos_proprios", "conta": "Tributos", "medida": 20.0})
        _add(con, "tesouro_dca", "2025-receita_corrente", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "receita_corrente", "conta": "RC", "medida": 100.0})
        _add(con, "tesouro_fiscal", "2025-dtp_pct_rcl", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "dtp_pct_rcl", "conta": "DTP/RCL", "medida": 37.5, "unidade": "%"})
        _add(con, "sus_cnes", "2026-cnes_ubs", "atual", {"data": "2026-01-01", "ano": 2026, "indicador": "cnes_ubs", "conta": "UBS", "medida": 6})
        _add(con, "ibge_esgoto", "2022-46292", "censo", {"data": "2022-01-01", "ano": 2022, "indicador": "46292", "conta": "Total", "medida": 1000})
        _add(con, "ibge_esgoto", "2022-46290", "censo", {"data": "2022-01-01", "ano": 2022, "indicador": "46290", "conta": "Rede", "medida": 900})

        t = temas(con, "2025")
        self.assertEqual(t["grupos"]["saude"]["variacao_pct"], 10.0)
        self.assertEqual(t["grupos"]["saude"]["variacao_real_pct"], 0.0)
        self.assertIn("real pelo IPCA", html_temas(t))

        p = painel(con, "2025")
        self.assertEqual(p["pib_real"]["valor"], 1000000.0)

        r = comparacao(con, "2025")
        taq = r["municipios"][0]["indicadores"]
        self.assertEqual(taq["pib_hab"], 40.0)
        self.assertEqual(taq["tributos_pct"], 20.0)
        self.assertEqual(taq["dtp_pct_rcl"], 37.5)
        self.assertEqual(taq["cnes_ubs"], 6)
        self.assertEqual(taq["esgoto_censo_pct"], 90.0)
        self.assertIn("PIB por habitante", html_comparacao(r))

    def test_domicilios_sinisa_agua_residuos_pnae_tce_escola(self):
        # 1. IBGEDomicilios (agua e lixo ignorando "-")
        agua_raw = json.dumps([{
            "id": "381", "unidade": "Unidades",
            "resultados": [
                {"classificacoes": [{"id": "1821", "categoria": {"72129": "Total"}}],
                 "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "1000"}}]},
                {"classificacoes": [{"id": "1821", "categoria": {"72144": "Rede principal"}}],
                 "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "850"}}]},
                {"classificacoes": [{"id": "1821", "categoria": {"72149": "Carro-pipa"}}],
                 "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "-"}}]},
            ],
        }]).encode("utf-8")
        ag = dict(IBGEDomicilios().limpar("agua", agua_raw))
        self.assertEqual(ag["2022-agua_72144"]["medida"], 850)
        self.assertNotIn("2022-agua_72149", ag)

        lixo_raw = json.dumps([{
            "id": "381", "unidade": "Unidades",
            "resultados": [
                {"classificacoes": [{"id": "67", "categoria": {"10972": "Total"}}],
                 "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "1000"}}]},
                {"classificacoes": [{"id": "67", "categoria": {"2520": "Coletado"}}],
                 "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "920"}}]},
            ],
        }]).encode("utf-8")
        lx = dict(IBGEDomicilios().limpar("lixo", lixo_raw))
        self.assertEqual(lx["2022-lixo_2520"]["medida"], 920)

        # 2. SinisaAgua & SinisaResiduos
        sa_raw = json.dumps({
            "url": "https://ex/agua.zip", "sha256_zip": "x",
            "codigos": {k: k for k in SinisaAgua.campos},
            "unidades": SinisaAgua.campos,
            "titulos": dict.fromkeys(SinisaAgua.campos, "Ind Água"),
            "municipio": {"A": "3553807", "J": "SABESP", "IAG0001": "90.18", "IAG0002": "98.63",
                          "IAG2013": "25.13", "IAG2009": "11.09", "IFA2002": "4.78", "IFA2005": "623.22"},
        }).encode("utf-8")
        self.assertEqual(len(SinisaAgua().limpar("2024", sa_raw)), 6)

        sr_raw = json.dumps({
            "url": "https://ex/res.zip", "sha256_zip": "y",
            "codigos": {k: k for k in SinisaResiduos.campos},
            "unidades": SinisaResiduos.campos,
            "titulos": dict.fromkeys(SinisaResiduos.campos, "Ind Resíduos"),
            "municipio": {"B": "3553807", "IRS0001": "80.44", "IRS0005": "64.35", "IRS1004": "0.82",
                          "IRS3001": "0.97", "IRS3002": "0", "IFR2002": "166.29", "IFR2003": "95.12"},
        }).encode("utf-8")
        self.assertEqual(len(SinisaResiduos().limpar("2024", sr_raw)), 7)

        # 3. FNDEPnae (detalhar=True e detalhar=False) + EmendasFederais (detalhar=False)
        html_fnde = (
            "<table><tr><td>10/MAR/2025</td><td>OB001</td><td>1.200,50</td><td>001</td><td>PNAE - CRECHE</td></tr>"
            "<tr><td>12/ABR/2025</td><td>OB002</td><td>800,00</td><td>002</td><td>PNAE - FUNDAMENTAL</td></tr></table>"
        ).encode("latin1")
        p_det = FNDEPnae().limpar("2025", html_fnde)
        self.assertEqual(len(p_det), 3)
        self.assertEqual(p_det[0][1]["medida"], 2000.5)
        fn_reg = FNDEPnae()
        fn_reg.detalhar = False
        self.assertEqual(len(fn_reg.limpar("2025", html_fnde)), 1)

        em_reg = EmendasFederais()
        em_reg.detalhar = False
        em_reg.ibge = "3521804"
        em_reg.municipio = "Itaí"
        em_raw = json.dumps({
            "por_favorecido": [
                {"UF Favorecido": "SP", "Município Favorecido": "ITAÍ", "Ano/Mês": "202504", "Valor Recebido": "100000,00"},
                {"UF Favorecido": "SP", "Município Favorecido": "ITAÍ", "Ano/Mês": "202509", "Valor Recebido": "50000,00"},
            ],
        }).encode("utf-8")
        em_ag = em_reg.limpar("historico", em_raw)
        self.assertEqual(em_ag[0][1]["medida"], 150000.0)

        # 4. LicitacoesItai & TCEResumoRegional
        it_lic = LicitacoesItai().limpar("2025", json.dumps([
            {"id": 7, "categoria": "Pregão", "processo": 1, "numero": 1, "ano": 2025, "data_abertura": "2025-02-01"}
        ]).encode("utf-8"))
        self.assertEqual(it_lic[0][1]["municipio_ibge"], "3521804")

        tce_raw = json.dumps({
            "escopo": "2025-01", "ibge": "3521804", "slug": "itai",
            "receita_liquida": 500000.0, "fpm_liquido": 200000.0, "sus_liquido": 50000.0,
            "fnde_liquido": 30000.0, "pago_total": 450000.0, "fornecedores_pagos": 42,
            "top_fornecedores": [{"fornecedor": "X", "pago": 100000.0}],
        }).encode("utf-8")
        tce_it = dict(TCEResumoRegional().limpar("2025-01", tce_raw))
        self.assertEqual(tce_it["2025-01-tce_pago"]["medida"], 450000.0)
        self.assertEqual(tce_it["2025-01-tce_fornecedores_pagos"]["medida"], 42)

        # 5. Escola com novos campos (docentes, escolas, ideb finais/medio)
        p13_raw = json.dumps([
            {"id": cid, "res": [{"localidade": "3553807", "res": {"2025": "10"}}]}
            for cid in Escola.campos["13"]
        ]).encode("utf-8")
        esc_itens = dict(Escola().limpar("13", p13_raw))
        self.assertEqual(esc_itens["2025-01-01-docentes_fund1_mun"]["unidade"], "docentes")
        self.assertEqual(esc_itens["2025-01-01-escolas_fund1_mun"]["unidade"], "escolas")

        # 6. Cruzamento em indicadores() e comparacao() + html_servicos
        con = _db_memoria()
        self.addCleanup(con.close)
        _add(con, "ibge_cidade", "est-2025", "estimativa", {"data": "2025-01-01", "ano": 2025, "indicador": "estimativa", "conta": "Pop", "medida": 25000})
        _add(con, "inep_escola", "2025-ideb_finais", "40", {"data": "2025-01-01", "ano": 2025, "indicador": "ideb_finais", "conta": "Ideb AF", "medida": 5.4})
        _add(con, "inep_escola", "2025-ideb_medio", "40", {"data": "2025-01-01", "ano": 2025, "indicador": "ideb_medio", "conta": "Ideb EM", "medida": 4.9})
        _add(con, "fnde_pnae", "2025-pnae_total", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "pnae_total", "conta": "PNAE", "medida": 300000.0})
        _add(con, "fnde_pnae", "2025-ob-1", "2025", {"data": "2025-03-01", "ano": 2025, "ordem_bancaria": "1", "valor": 1000.0})
        _add(con, "sinisa_agua", "2025-IAG0001", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "IAG0001", "conta": "Rede água", "medida": 90.18, "unidade": "Percentual", "prestador": "SABESP"})
        _add(con, "sinisa_residuos", "2025-IRS0001", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "IRS0001", "conta": "Coleta", "medida": 80.44, "unidade": "Percentual"})
        _add(con, "ibge_domicilios", "2022-agua_72129", "agua", {"data": "2022-01-01", "ano": 2022, "indicador": "agua_72129", "conta": "Total", "medida": 1000})
        _add(con, "ibge_domicilios", "2022-agua_72144", "agua", {"data": "2022-01-01", "ano": 2022, "indicador": "agua_72144", "conta": "Rede", "medida": 900})
        _add(con, "ibge_domicilios", "2022-lixo_10972", "lixo", {"data": "2022-01-01", "ano": 2022, "indicador": "lixo_10972", "conta": "Total", "medida": 1000})
        _add(con, "ibge_domicilios", "2022-lixo_2520", "lixo", {"data": "2022-01-01", "ano": 2022, "indicador": "lixo_2520", "conta": "Coletado", "medida": 950})
        _add(con, "cgu_emendas", "2025-em1", "historico", {"data": "2025-05-01", "ano": 2025, "competencia": "2025-05", "valor": 250000.0})

        ind = indicadores(con, "2025")
        self.assertEqual(ind["serie"][0]["ideb_medio"], 4.9)
        self.assertIn("Água (SINISA)", html_servicos(ind))

        cmp = comparacao(con, "2025")
        taq = cmp["municipios"][0]["indicadores"]
        self.assertEqual(taq["ideb_finais"], 5.4)
        self.assertEqual(taq["pnae_total"], 300000.0)
        self.assertEqual(taq["emendas_hab"], 10.0)
        self.assertEqual(taq["agua_censo_pct"], 90.0)
        self.assertEqual(taq["lixo_censo_pct"], 95.0)
        self.assertEqual(taq["IAG0001"], 90.18)
        self.assertEqual(taq["IRS0001"], 80.44)


if __name__ == "__main__":
    unittest.main()
