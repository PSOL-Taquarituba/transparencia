"""Testes unitários das fontes exclusivas e ampliadas de Taquarituba."""
import datetime as dt
import io
import json
import sqlite3
import unittest
from unittest.mock import patch
import zipfile

from acervo import banco
from acervo.compras import compras
from acervo.indicadores import indicadores
from acervo.servidor import html_compras, html_servicos
from acervo.taquarituba_fontes import (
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


class TestColetaItens(unittest.TestCase):
    def baixar(self, respostas):
        from acervo import taquarituba_fontes as t
        compra = dict(anoCompra=2024, sequencialCompra=10)
        with patch.object(t.banco, "ARQUIVO_BANCO") as db, patch.object(t.time, "sleep"), \
             patch.object(t, "paginar_pncp", side_effect=[[compra], [], [], []]), \
             patch.object(t, "baixar_url", side_effect=respostas):
            db.is_file.return_value = False
            return json.loads(PNCPItens().baixar("2024-03"))

    def test_paginas_de_itens(self):
        inicio = json.dumps([{"numeroItem": i} for i in range(1, 101)]).encode()
        with self.assertRaisesRegex(ValueError, "item 1 repetido"):
            self.baixar([inicio, b'[{"numeroItem":1}]'])
        for fim in (b"", b'[{}]', b'[{"numeroItem":null}]'):
            with self.subTest(fim=fim), self.assertRaises(ValueError):
                self.baixar([inicio, fim])
        self.assertEqual(len(self.baixar([inicio, None])), 100)
        self.assertEqual(len(self.baixar([inicio, b'[{"numeroItem":101}]'])), 101)

    def test_resultado_anunciado(self):
        item = b'[{"numeroItem":1,"temResultado":true}]'
        for resposta in (None, b"", b"[]", b"{}"):
            with self.subTest(resposta=resposta), self.assertRaisesRegex(ValueError, "resultado anunciado"):
                self.baixar([item, resposta])
        self.assertEqual(len(self.baixar([item, b'[{"id":1},{"id":2}]'])[0]["resultados"]), 2)


def _db_memoria():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(banco.ESQUEMA)
    return con


def _add(con, fonte, chave, escopo, dados):
    texto = json.dumps(dados, ensure_ascii=False, sort_keys=True)
    h = banco.sha256(texto)
    con.execute("INSERT OR IGNORE INTO versoes(hash, dados) VALUES (?, ?)", (h, texto))
    con.execute(
        "INSERT INTO registros(fonte, chave, escopo, hash, data, valor, orgao, pessoa, titulo, busca, "
        "primeira_execucao, ultima_execucao, alterado_em, removido) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (fonte, chave, escopo, h, dados.get("data"), dados.get("valor"),
         dados.get("orgao"), dados.get("pessoa"), dados.get("titulo"), "", 1, 1, "2026-01-01"),
    )


class TestTaquaritubaFontes(unittest.TestCase):
    def test_concursos_e_camara_cargos(self):
        bruto = json.dumps([{
            "id": 35, "categoria": "Processo Seletivo", "numero": 1, "ano": 2025,
            "data_acolhimento": "2025-05-23T09:00:00", "data_disputa": "2025-07-13T00:00:00",
            "objeto": "PROCESSO SELETIVO 01-2025", "resumo": "Edital de provas",
        }]).encode("utf-8")
        itens = dict(PrefeituraConcursos().limpar("2025", bruto))
        self.assertIn("2025-conc-35", itens)
        self.assertEqual(itens["2025-conc-35"]["data"], "2025-05-23")

        linhas_cam = [
            {"EMPRESA": "001", "ID": "10", "REGISTRO": "1", "CARGO": "Procurador Jurídico", "DATADESLIGAMENTO": ""},
            {"EMPRESA": "001", "ID": "11", "REGISTRO": "2", "CARGO": "Assessor", "DATADESLIGAMENTO": "2025-01-10"},
        ]
        ag = CamaraServidores().agregar("2025-12", linhas_cam)
        self.assertNotIn(b"Procurador Juridico", ag)  # uppercased sem nome pessoal
        itens_c = dict(CamaraServidores().limpar("2025-12", ag))
        self.assertEqual(itens_c["2025-12-01-total"]["medida"], 1)

    def test_camara_scraper_html(self):
        cam = CamaraProposicoes()
        h_ver = """
        <th>Vereadores eleitos para o mandato da 26º LEGISLATURA</th>
        <tr class="link-vereador"><td><a href="?pag=x&idver=176&idleg=22">BRUNO COSTA - BRUNO - PP</a></td></tr>
        """
        vers = cam._parse_vereadores(h_ver)
        self.assertEqual(len(vers), 1)
        self.assertEqual(vers[0]["partido"], "PP")
        self.assertEqual(vers[0]["nome"], "BRUNO COSTA")

        h_ind = """
        <table class="table table-bordered"><tr><td>
          <div class='row'><div><h4>Indicação Nº 0126-2025</h4></div></div><hr class='hrListagem'>
          <div class='row'><div><h4>Data Inicial:</h4> 18/12/2025</div><div><h4>Situação</h4>DEFERIDO</div></div>
          <div class='row'><div><h4>Autor:</h4>CLEBER MACHADO</div></div>
          <div class='row'><div><h4>Ementa:</h4>Placas em playgrounds.</div></div>
          <input type="hidden" name="id" value="13808" />
          <a href="?pag=x&id=13808">detalhes</a>
        </td></tr></table>
        """
        cards = cam._parse_cards(h_ind, "Indicação")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["data"], "2025-12-18")
        self.assertEqual(cards[0]["autor"], "CLEBER MACHADO")

        h_pauta = """
        <table class="table table-bordered">
          <tr><th>Nome sessão</th><th>Data Hora</th></tr>
          <tr><td><a href="?pag=p&id=638">14ª SESSÃO EXTRAORDINÁRIA<div>Clique para visualizar</div></a></td>
              <td><a href="?pag=p&id=638">30/11/2026 22:00</a></td></tr>
        </table>
        """
        pautas = cam._parse_pautas(h_pauta)
        self.assertEqual(len(pautas), 1)
        self.assertEqual(pautas[0]["data"], "2026-11-30")

    def test_iegm_drenagem_pnate(self):
        colunas = ["exercicio_ref", "ano_apuracao", "codigo_municipio", "nome", "iegm", "iplanejamento",
                   "ifiscal", "ieduc", "isaude", "iamb", "icidade", "igov"]
        iegm_raw = json.dumps({
            "metadata": [{"colName": c} for c in colunas],
            "resultset": [[2024, 2025, 3521804, "Itaí", "C+", "C+", "B", "C+", "C+", "C+", "C", "A"],
                          [2024, 2025, 3553807, "Taquarituba", "C+", "C", "B+", "B", "B", "C", "C", "C+"]],
        }).encode("utf-8")
        iegm = dict(TCEIegm().limpar("2024", iegm_raw))
        self.assertEqual(len(iegm), 8)
        self.assertEqual(iegm["2024-iEgm"]["conceito"], "C+")
        self.assertEqual(iegm["2024-iEgm"]["medida"], 2)
        self.assertEqual(iegm["2024-iFiscal"]["medida"], 4)
        self.assertEqual(iegm["2024-iEgm"]["data"], "2024-12-31")
        self.assertEqual(iegm["2024-iEgm"]["ano_apuracao"], 2025)

        dren_raw = json.dumps({
            "ibge": "3553807", "ano": 2024,
            "codigos": {"N": "IGE0001", "Y": "IAP0001", "AK": "IGR0004"},
            "titulos": {"N": "Área urbanizada", "Y": "Vias pavimentadas", "AK": "Realocadas"},
            "unidades": {"N": "%", "Y": "percentual", "AK": "pessoas"},
            "valores": {"A": "3553807", "G": "MEIO AMBIENTE", "N": "0.97", "Y": "85.71", "AK": "Não Calc.- Div/0"},
        }).encode("utf-8")
        dren = dict(SinisaDrenagem().limpar("2024", dren_raw))
        self.assertEqual(dren["2024-IAP0001"]["medida"], 85.71)
        self.assertNotIn("2024-IGR0004", dren)

        pnate_html = """
        <table><tr>
          <td>10/MAR/2025</td><td>9001</td><td>12.500,50</td><td>001</td><td>PNATE FUNDAMENTAL</td>
        </tr></table>
        """.encode("latin-1")
        pnate = dict(FNDEPnate().limpar("2025", pnate_html))
        self.assertEqual(pnate["2025-pnate_total"]["medida"], 12500.5)
        self.assertEqual(len(pnate), 2)

    def test_mds_demografia_economia_pncp_itens(self):
        mds_raw = json.dumps({"response": {"docs": [{
            "anomes_s": "202610", "cadun_qtd_familias_cadastradas_i": 3546,
            "qtd_familias_beneficiarias_bolsa_familia_i": 1152, "pbf_vlr_medio_benef_f": 745.92,
            "bpc_ben_i": 1099, "bpc_val_f": 1781536.0,
        }]}}).encode("utf-8")
        mds = dict(MDSProtecaoSocial().limpar("2026", mds_raw))
        self.assertEqual(mds["202610-pbf_familias"]["medida"], 1152)
        self.assertAlmostEqual(mds["202610-pbf_repasse_estimado"]["medida"], round(1152 * 745.92, 2))

        dem_raw = json.dumps([{
            "id": "93", "variavel": "População", "unidade": "Pessoas",
            "resultados": [{"classificacoes": [{"id": "1", "categoria": {"1": "Urbana"}}],
                            "series": [{"localidade": {"id": "3553807"}, "serie": {"2022": "20850"}}]}],
        }]).encode("utf-8")
        dem = dict(IBGEDemografia().limpar("urbano_rural", dem_raw))
        self.assertEqual(dem["2022-urbano_rural_1"]["medida"], 20850)

        eco_raw = json.dumps([{
            "id": "706", "variavel": "Unidades locais", "unidade": "Unidades",
            "resultados": [{"classificacoes": [], "series": [{"localidade": {"id": "3553807"}, "serie": {"2021": "1319", "2022": "0"}}]}],
        }]).encode("utf-8")
        eco = dict(IBGEEconomiaAgro().limpar("cempre", eco_raw))
        self.assertEqual(eco["2021-cempre_v706"]["medida"], 1319)
        self.assertNotIn("2022-cempre_v706", eco)

        pncp_raw = json.dumps([{
            "compra": {"anoCompra": 2025, "sequencialCompra": 10, "numeroCompra": "001", "dataPublicacaoPncp": "2025-04-01"},
            "item": {"numeroItem": 1, "descricao": "ARROZ TIPO 1 5KG", "unidadeMedida": "PCT", "quantidade": 100, "valorUnitarioEstimado": 25.0, "valorTotal": 2500.0},
            "resultado": {"valorUnitarioHomologado": 22.5, "valorTotalHomologado": 2250.0, "nomeRazaoSocialFornecedor": "DISTRIBUIDORA X", "niFornecedor": "12345678000199"},
        }]).encode("utf-8")
        it = dict(PNCPItens().limpar("2025-04", pncp_raw))
        self.assertEqual(it["2025-10-1"]["valor"], 2250.0)
        self.assertEqual(it["2025-10-1"]["pessoa"], "DISTRIBUIDORA X")

    def test_integracao_indicadores_compras_servidor(self):
        con = _db_memoria()
        self.addCleanup(con.close)
        _add(con, "fnde_pnate", "2025-pnate_total", "2025", {"data": "2025-12-31", "ano": 2025, "indicador": "pnate_total", "conta": "PNATE", "medida": 120000.0})
        _add(con, "sinisa_drenagem", "2024-IAP0001", "2024", {"data": "2024-12-31", "ano": 2024, "indicador": "IAP0001", "conta": "Vias pavimentadas", "medida": 85.71, "unidade": "percentual", "prestador": "MEIO AMBIENTE"})
        _add(con, "tce_iegm", "2024-iEgm", "atual", {"data": "2024-12-31", "ano": 2024, "indicador": "iEgm", "conta": "IEG-M Geral", "conceito": "C+", "medida": 2})
        _add(con, "mds_protecao", "202610-pbf_familias", "2026", {"data": "2026-10-01", "ano": 2026, "competencia": "2026-10", "indicador": "pbf_familias", "conta": "Bolsa Família", "medida": 1152, "unidade": "familias"})
        _add(con, "camara_cargos", "2025-12-total", "2025-12", {"data": "2025-12-01", "ano": 2025, "competencia": "2025-12", "indicador": "total", "medida": 20, "vinculos": 20})
        _add(con, "camara_proposicoes", "ver-1", "vereadores", {"data": "2026-01-01", "ano": 2026, "tipo_ato": "Vereador", "pessoa": "VEREADOR X", "partido": "PP"})
        _add(con, "prefeitura_concursos", "2025-conc-35", "2025", {"data": "2025-05-23", "ano": 2025, "titulo": "PS 01/2025"})
        _add(con, "ibge_demografia", "2022-urbano_rural_1", "urbano_rural", {"data": "2022-01-01", "ano": 2022, "indicador": "urbano_rural_1", "conta": "Urbana", "medida": 20850, "unidade": "pessoas"})
        _add(con, "ibge_economia", "2021-cempre_v706", "cempre", {"data": "2021-01-01", "ano": 2021, "indicador": "cempre_v706", "conta": "Unidades locais", "medida": 1319, "unidade": "Unidades"})
        _add(con, "pncp_itens", "2025-10-1", "2025-04", {"data": "2025-04-01", "ano": 2025, "valor": 2250.0, "ano_compra": 2025, "sequencial_compra": 10, "descricao": "ARROZ", "unidade_medida": "PCT", "quantidade": 100, "valor_unitario_homologado": 22.5, "valor_total_homologado": 2250.0, "pessoa": "FORN X"})

        ind = indicadores(con, "2025")
        self.assertEqual(ind["iegm"]["iEgm"]["conceito"], "C+")
        self.assertEqual(ind["protecao_social"]["competencia"], "2026-10")
        self.assertEqual(ind["camara"]["quadro_atual"]["servidores"], 20)
        self.assertEqual(ind["concursos"]["total"], 1)
        hs = html_servicos(ind)
        self.assertIn("IEG-M (TCE-SP)", hs)
        self.assertIn("Proteção social", hs)
        self.assertIn("Câmara Municipal", hs)

        cmp = compras(con, "2025")
        self.assertEqual(cmp["itens_resumo"]["total_itens"], 1)
        self.assertIn("Itens e preços unitários no PNCP", html_compras(cmp))


if __name__ == "__main__":
    unittest.main()
