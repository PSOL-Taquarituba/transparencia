"""Testes de regressão dos apontamentos das reviews de 16/12/2026 (review-codex.md e review-lead.md).

Cada classe cita o apontamento: C = Codex, L = Lead, P = descoberta própria (IDs de IMPLEMENTACAO-REVIEWS.md).
Tudo roda em banco em memória ou em pasta temporária: nada toca dados/ nem a rede.
"""
import csv
import html
import io
import json
import re
import urllib.parse
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from acervo import banco, checar_site, coletar, servidor
from acervo.compras import compras
from acervo.fontes_extra import TCEObras
from acervo.novas_fontes import FNDEPnae, ordens_fnde, paginar_pncp, sem_repetidas
from acervo.privacidade import cpf_valido, mascarar_obj, mascarar_texto, termo_e_cpf
from acervo.taquarituba_fontes import CamaraProposicoes, FNDEPnate, PNCPItens, PrefeituraConcursos, _sem_copias
from acervo.temas import temas

CPF = "52998224725"            # CPF fictício com dígitos verificadores válidos (exemplo clássico de documentação)
CPF_FMT = "529.982.247-25"
MASCARA = "***.982.247-**"


def _db(teste):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(banco.ESQUEMA)
    teste.addCleanup(con.close)
    return con


class TestExportacaoBusca(unittest.TestCase):
    def test_busca_geral_encontra_cnpj_nos_dois_formatos(self):
        con = _db(self)
        docs = ["05.340.639/0001-30", "05340639000130", "05340639000131"]
        _rodar(con, [(doc, dict(titulo="Merenda", fornecedor_documento=doc)) for doc in docs],
               fonte="pncp_contratos")
        for doc in docs[:2]:
            self.assertEqual(servidor.buscar_registros(con, {"q": doc}, 50)[0], 2)
            self.assertEqual(servidor.buscar_registros(con, {"q": "merenda " + doc}, 50)[0], 2)
            self.assertEqual(servidor.buscar_registros(con, {"q": "outro " + doc}, 50)[0], 0)

    def test_formulario_preserva_recorte_da_busca(self):
        p = dict(ano="2024", orgao="Educação & Saúde", pessoa='A "B"', evento="Valor Pago",
                 escopo="2024-05", valor_min="0", valor_max="10,00", desde="2024-05",
                 ate="31/05/2024", removidos="1", pagina="3")
        corpo = servidor.form_filtros(p)
        valores = {k: html.unescape(v) for k, v in re.findall(r'name="(\w+)"[^>]* value="([^"]*)"', corpo)}
        for k in ("ano", "orgao", "pessoa", "evento", "escopo", "valor_min", "valor_max", "desde"):
            self.assertEqual(valores[k], p[k])
        self.assertIn('type="text" name="desde"', corpo)
        self.assertIn('type="date" name="ate" value="2024-05-31"', corpo)
        self.assertIn('<option value="1" selected>somente removidos', corpo)
        self.assertIn("<details open>", corpo)
        self.assertNotIn('name="pagina"', corpo)

    def test_filtros_recusam_intervalos_invalidos(self):
        for p in (dict(ate="29/02/2025"), dict(desde="2026-04-31"),
                  dict(desde="2026-03", ate="2026-02"), dict(valor_min="0", valor_max="-0,01")):
            with self.subTest(p=p), self.assertRaises(ValueError):
                servidor.filtros_registros(p)
        servidor.filtros_registros(dict(desde="29/02/2024", ate="2024-02", valor_min="0", valor_max="0"))

    def test_pagina_final_tem_mesmos_ids_no_html_json_csv(self):
        con = _db(self)
        _rodar(con, _itens(servidor.POR_PAGINA + 3), fonte="pncp_licitacoes")
        p = {"pagina": "2", "limite": "500", "formato": "csv", "q": "Item",
             "fonte": "pncp_licitacoes", "ordem": "valor"}
        corpo = servidor.lista_html(con, p)
        ids = re.findall(r'href="/registro/(\d+)"', corpo)
        self.assertEqual(len(ids), 3)
        links = re.findall(r'href="/api/registros\?([^"]+)"', corpo)
        self.assertEqual(len(links), 2)
        for link, formato in zip(links, [None, "csv"]):
            params = dict(urllib.parse.parse_qsl(html.unescape(link)))
            self.assertEqual(params.get("formato"), formato)
            for k in ("q", "fonte", "ordem", "pagina"):
                self.assertEqual(params[k], p[k])
            linhas = servidor.buscar_registros(con, params, int(params["limite"]))[3]
            self.assertEqual(ids, [str(r["id"]) for r in linhas])

    def test_csv_preserva_identidade_do_acervo_e_da_origem(self):
        pedido = mock.Mock()
        dados = {"id": "externo", "dados_id": "outro", "fonte": "origem", "removido_na_origem": 1}
        servidor.Manipulador.csv(pedido, [{"id": 42, "fonte": "camara_proposicoes", "removido": 0,
                                           "dados": json.dumps(dados)}])
        leitor = csv.DictReader(io.StringIO(pedido.enviar.call_args.args[1].lstrip("\ufeff")))
        self.assertEqual(len(leitor.fieldnames), len(set(leitor.fieldnames)))
        self.assertEqual(next(leitor), {"id": "42", "fonte": "camara_proposicoes", "removido_na_origem": "0",
                                        "dados_dados_id": "externo", "dados_id": "outro", "dados_fonte": "origem",
                                        "dados_removido_na_origem": "1"})


class Falsa:
    def __init__(self, itens, id="falsa"):
        self.id, self.itens = id, itens

    def baixar(self, escopo):
        return b"{}"

    def limpar(self, escopo, bruto):
        return self.itens[escopo] if isinstance(self.itens, dict) else self.itens


def _rodar(con, itens, escopos=("2026",), fonte="falsa", **kw):
    with mock.patch.object(coletar, "guardar_bruto", return_value={"arquivo": "x", "escopo": "x", "bytes": 0, "sha256": "x"}):
        return coletar.executar_fonte(con, Falsa(itens, fonte), list(escopos), **kw)


def _itens(n, prefixo="k", **campos):
    return [(f"{prefixo}{i}", {"titulo": f"Item {i}", "data": "2026-01-02", "valor": 10.0 + i, **campos}) for i in range(n)]


def _soma_ativa(con):
    return con.execute("SELECT ROUND(SUM(valor), 2) FROM registros WHERE removido=0").fetchone()[0]


def _foto(con):
    return [tuple(r) for r in con.execute("SELECT chave, hash, valor, titulo, removido FROM registros ORDER BY chave")]


# ---------------------------------------------------------------- coleta incompleta (C1, L5, L6)

class TestColetaIncompleta(unittest.TestCase):
    def test_perda_de_exatamente_metade_preserva_o_periodo(self):            # C1
        con = _db(self)
        _rodar(con, _itens(20))
        self.assertEqual(_soma_ativa(con), 390.0)
        self.assertEqual(_rodar(con, _itens(10)), "alerta")
        self.assertEqual(_soma_ativa(con), 390.0)
        e = con.execute("SELECT * FROM execucoes ORDER BY id DESC").fetchone()
        self.assertEqual((e["removidos"], e["novos"], e["alterados"]), (0, 0, 0))
        self.assertIn("não gravada por segurança", e["mensagem"])
        self.assertEqual(coletar.escopos_pendentes(con, "falsa"), ["2026"])   # o deploy repete o período

    def test_perda_de_menos_de_dez_itens_tambem_e_pega(self):                # C1: 3 de 20 vieram
        con = _db(self)
        _rodar(con, _itens(20))
        self.assertEqual(_rodar(con, _itens(3)), "alerta")
        self.assertEqual(_soma_ativa(con), 390.0)

    def test_periodo_recusado_nao_grava_nem_alteracoes_nem_novos(self):      # L5
        con = _db(self)
        _rodar(con, _itens(20))
        antes = _foto(con)
        parcial = _itens(5)
        parcial[0][1].update(valor=999.0, titulo="TROCADO")
        parcial.append(("novo1", {"titulo": "Novo", "data": "2026-01-02", "valor": 1.0}))
        self.assertEqual(_rodar(con, parcial), "alerta")
        self.assertEqual(_foto(con), antes)

    def test_um_item_corrigido_de_vinte_nao_vira_mistura(self):             # C1
        con = _db(self)
        _rodar(con, _itens(20))
        antes = _foto(con)
        so_um = _itens(1)
        so_um[0][1]["valor"] = 500.0
        self.assertEqual(_rodar(con, so_um), "alerta")
        self.assertEqual(_foto(con), antes)

    def test_fonte_pequena_tambem_e_protegida(self):                         # L6: 9 ativos, vieram 4
        con = _db(self)
        _rodar(con, _itens(9))
        self.assertEqual(_rodar(con, _itens(4)), "alerta")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros WHERE removido=0").fetchone()[0], 9)
        con2 = _db(self)
        _rodar(con2, _itens(2))
        self.assertEqual(_rodar(con2, _itens(1)), "alerta")                 # 1 de 2 = metade

    def test_remocao_pequena_e_troca_de_item_unico_passam(self):
        con = _db(self)
        _rodar(con, _itens(20))
        self.assertEqual(_rodar(con, _itens(19)), "ok")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros WHERE removido=1").fetchone()[0], 1)
        con2 = _db(self)
        _rodar(con2, _itens(1))
        self.assertEqual(_rodar(con2, _itens(1, prefixo="z")), "ok")        # período de 1 item: troca normal

    def test_remocao_legitima_confirmada_com_forcar(self):                   # C1: --forcar não fica vetado
        con = _db(self)
        _rodar(con, _itens(20))
        self.assertEqual(_rodar(con, _itens(5), forcar=True), "ok")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros WHERE removido=1").fetchone()[0], 15)
        self.assertTrue(banco.verificar_cadeia(con, conferir_brutos=False)["ok"])

    def test_resposta_vazia_nunca_remove(self):
        con = _db(self)
        _rodar(con, _itens(20))
        for forcar in (False, True):
            self.assertEqual(_rodar(con, [], forcar=forcar), "alerta")
            self.assertEqual(_soma_ativa(con), 390.0)

    def test_campo_perdido_em_fonte_pequena(self):                           # L6 (conferência de formato)
        con = _db(self)
        _rodar(con, _itens(4))
        quebrado = _itens(4)
        for _, d in quebrado:
            d["titulo"] = ""
        self.assertEqual(_rodar(con, quebrado), "alerta")

    def test_chave_nova_em_massa_e_mudanca_de_formato_da_origem(self):
        con = _db(self)
        _rodar(con, _itens(6))
        self.assertEqual(_rodar(con, _itens(6, prefixo="outro")), "alerta")
        msg = con.execute("SELECT mensagem FROM execucoes ORDER BY id DESC").fetchone()[0]
        self.assertIn("identificação dos itens", msg)

    def test_duplicidade_e_paginacao(self):                                  # C9
        itens = [("a", {"v": 1}), ("a", {"v": 1}), ("b", {"v": 2})]
        self.assertEqual(sem_repetidas(itens), [("a", {"v": 1}), ("b", {"v": 2})])
        with self.assertRaises(ValueError):
            sem_repetidas([("a", {"v": 1}), ("a", {"v": 2})])
        self.assertEqual(len(_sem_copias([("p-1", {"x": 1}), ("p-1", {"x": 1})])), 1)

        def pagina(url, params=None, **kw):
            return json.dumps({"data": [{"numeroControlePNCP": str(params["pagina"])}], "totalRegistros": 3,
                               "paginasRestantes": 2 - params["pagina"]}).encode()
        with mock.patch("acervo.novas_fontes.baixar_url", side_effect=pagina):
            with self.assertRaisesRegex(ValueError, "anunciou 3"):
                paginar_pncp("contratos", {})


class TestPrazoECodigos(unittest.TestCase):                                 # C7
    def test_prazo_esgotado_fica_pendente_sem_contar_falha(self):
        con = _db(self)
        relogio = iter([0.0, 0.0, 10_000.0, 10_000.0, 10_000.0])
        with mock.patch.object(coletar.time, "monotonic", side_effect=lambda: next(relogio)):
            st = _rodar(con, {"a": _itens(2), "b": _itens(2, "x")}, escopos=("a", "b"), prazo=60)
        self.assertEqual(st, "parcial")
        self.assertEqual(coletar.escopos_pendentes(con, "falsa"), ["b"])
        for _ in range(5):       # pulos por prazo não esgotam as 3 tentativas
            con.execute("INSERT INTO execucoes(fonte, escopos, inicio, fim, status, mensagem, hash_eventos, "
                        "hash_anterior, hash) VALUES ('falsa', '[\"b\"]', '', '', 'parcial', ?, '', '', '')",
                        (f"b: {coletar.MSG_PRAZO}",))
        self.assertEqual(coletar.escopos_pendentes(con, "falsa"), ["b"])

    def test_codigo_de_saida(self):
        self.assertEqual(coletar.codigo_saida(["ok", "alerta"]), 0)
        self.assertEqual(coletar.codigo_saida(["ok", "parcial"]), 2)
        self.assertEqual(coletar.codigo_saida(["erro", "ok"]), 2)
        self.assertEqual(coletar.codigo_saida(["erro", "erro"]), 1)
        self.assertEqual(coletar.SAIDA_PULADA, 75)

    @unittest.skipUnless(hasattr(__import__("os"), "fork"), "trava de coleta só existe no Linux")
    def test_trava_ocupada_sai_com_75(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(banco, "PASTA_DADOS", Path(tmp)):
            f = open(Path(tmp) / "coleta.lock", "w")
            fcntl.flock(f, fcntl.LOCK_EX)
            pid = __import__("os").fork()
            if pid == 0:
                try:
                    coletar.travar()
                finally:
                    __import__("os")._exit(1)
            _, status = __import__("os").waitpid(pid, 0)
            self.assertEqual(__import__("os").WEXITSTATUS(status), 75)
            f.close()


# ---------------------------------------------------------------- auditoria (C4, L2)

class TestAuditoriaDoEstado(unittest.TestCase):
    def _banco(self):
        con = _db(self)
        _rodar(con, _itens(4))
        mudou = _itens(4)
        mudou[0][1]["valor"] = 99.0
        _rodar(con, mudou)
        _rodar(con, _itens(1), forcar=True)        # remove 3
        _rodar(con, _itens(4))                      # 3 reaparecem
        self.assertTrue(banco.verificar_cadeia(con, conferir_brutos=False)["ok"])
        return con

    def test_editar_valor_exibido_quebra_a_verificacao(self):
        con = self._banco()
        con.execute("UPDATE registros SET valor=999 WHERE chave='k1'")
        r = banco.verificar_cadeia(con, conferir_brutos=False)
        self.assertFalse(r["ok"])
        self.assertTrue(any("colunas diferentes" in p and "valor" in p for p in r["problemas"]))

    def test_apontar_para_versao_forjada_quebra_a_verificacao(self):
        con = self._banco()
        dados = {"titulo": "Item 1", "data": "2026-01-02", "valor": 5000.0}
        texto = banco.canonico(dados)
        h = banco.sha256(texto)
        con.execute("INSERT INTO versoes VALUES (?, ?)", (h, texto))
        con.execute("UPDATE registros SET hash=?, valor=5000 WHERE chave='k1'", (h,))
        r = banco.verificar_cadeia(con, conferir_brutos=False)
        self.assertFalse(r["ok"])
        self.assertTrue(any("versão diferente" in p for p in r["problemas"]))

    def test_desfazer_remocao_quebra_a_verificacao(self):
        con = self._banco()
        _rodar(con, _itens(1), forcar=True)
        con.execute("UPDATE registros SET removido=0")
        self.assertFalse(banco.verificar_cadeia(con, conferir_brutos=False)["ok"])

    def test_resultado_explica_o_limite(self):
        r = banco.verificar_cadeia(self._banco(), conferir_brutos=False)
        self.assertIn("ultimo_hash", r)
        self.assertIn("fora do servidor", r["limite"])
        self.assertEqual(r["registros_conferidos"], 4)


# ---------------------------------------------------------------- somas, filtros e API (C3, L3, C6, L12)

def _tce(con):
    """O mesmo empenho de R$ 100 nas três etapas: o desembolso é R$ 100, não R$ 300."""
    _rodar(con, [(f"2026-01|PREF|1|{ev}|2026-01-10|100.0",
                  {"data": "2026-01-10", "valor": 100.0, "orgao": "PREFEITURA MUNICIPAL DE TAQUARITUBA",
                   "pessoa": "EMPRESA A", "evento": ev, "empenho": "1", "titulo": f"{ev} 1"})
                 for ev in ("Empenhado", "Valor Liquidado", "Valor Pago")],
           escopos=("2026-01",), fonte="tce_despesas")


class TestSomas(unittest.TestCase):
    def test_etapas_da_despesa_nao_se_somam(self):
        con = _db(self)
        _tce(con)
        total, soma, _, _, info = servidor.buscar_registros(con, {"fonte": "tce_despesas"}, 50)
        self.assertEqual(total, 3)
        self.assertIsNone(soma)
        self.assertIn("evento", info["aviso"])
        _, soma, _, _, info = servidor.buscar_registros(con, {"fonte": "tce_despesas", "evento": "Valor Pago"}, 50)
        self.assertEqual(soma, 100.0)
        self.assertIsNone(info["aviso"])
        self.assertIsNone(servidor.buscar_registros(con, {}, 50)[1])          # sem fonte, sem soma

    def test_correcao_do_tce_fica_ligada_ao_item_antigo(self):                # L7
        con = _db(self)
        _tce(con)
        # A origem corrige a data do pagamento: a chave muda, o item antigo sai e entra outro.
        _rodar(con, [(f"2026-01|PREF|1|{ev}|{d}|100.0",
                      {"data": d, "valor": 100.0, "orgao": "PREFEITURA MUNICIPAL DE TAQUARITUBA",
                       "pessoa": "EMPRESA A", "evento": ev, "empenho": "1", "titulo": f"{ev} 1"})
                     for ev, d in (("Empenhado", "2026-01-10"), ("Valor Liquidado", "2026-01-10"),
                                   ("Valor Pago", "2026-01-12"))],
               escopos=("2026-01",), fonte="tce_despesas")
        novo = con.execute("SELECT * FROM registros WHERE chave LIKE '%Valor Pago|2026-01-12%'").fetchone()
        rel = servidor.relacionados(con, novo)
        self.assertEqual(len(rel), 1)                       # só o mesmo evento; Empenhado e Liquidado ficam de fora
        self.assertTrue(rel[0]["removido_na_origem"])
        self.assertEqual(rel[0]["data"], "2026-01-10")

    def test_ano_do_registro(self):
        con = _db(self)
        _tce(con)
        params = dict(fonte="tce_despesas", evento="Valor Pago", agrupar="ano", ano="2026")
        self.assertEqual(servidor.resumo(con, params)["grupos"][0]["total"], 100)
        for filtros in (dict(ano="2025"), dict(desde="2026-02")):
            self.assertEqual(servidor.resumo(con, params | filtros)["grupos"], [])
        with self.assertRaises(ValueError):
            servidor.resumo(con, params | dict(ano="26"))

    def test_resumo_por_fornecedor_e_por_evento(self):
        con = _db(self)
        _tce(con)
        r = servidor.resumo(con, {"fonte": "tce_despesas", "agrupar": "pessoa"})
        self.assertIsNone(r["grupos"][0]["total"])
        self.assertTrue(r["aviso"])
        r = servidor.resumo(con, {"fonte": "tce_despesas", "agrupar": "pessoa", "evento": "Valor Pago"})
        self.assertEqual(r["grupos"][0]["total"], 100.0)
        r = servidor.resumo(con, {"fonte": "tce_despesas", "agrupar": "evento"})
        self.assertEqual({g["grupo"]: g["total"] for g in r["grupos"]},
                         {"Empenhado": 100.0, "Valor Liquidado": 100.0, "Valor Pago": 100.0})

    def test_valor_ausente_nao_vira_zero_e_soma_fica_parcial(self):
        con = _db(self)
        _rodar(con, [("r1", {"data": "2026-01-01", "valor": 100.0, "titulo": "a"}),
                     ("r2", {"data": "2026-01-01", "valor": None, "titulo": "b"}),
                     ("r3", {"data": "2026-01-01", "valor": -30.0, "titulo": "dedução"})],
               escopos=("2026-01",), fonte="tce_receitas")
        _, soma, _, _, info = servidor.buscar_registros(con, {"fonte": "tce_receitas"}, 50)
        self.assertEqual(soma, 70.0)                       # negativo (dedução) entra, ausente não
        self.assertEqual(info["valores_ausentes"], 1)
        self.assertTrue(info["parcial"])
        g = servidor.resumo(con, {"fonte": "tce_receitas", "agrupar": "ano"})["grupos"][0]
        self.assertEqual((g["total"], g["itens_sem_valor"]), (70.0, 1))

    def test_filtro_monetario(self):                                         # C6
        n = servidor.numero_param
        self.assertEqual(n("v", "1.000,00"), 1000.0)
        self.assertEqual(n("v", "1.000"), 1000.0)
        self.assertEqual(n("v", "1000.5"), 1000.5)
        self.assertEqual(n("v", "1000,50"), 1000.5)
        self.assertEqual(n("v", "-50"), -50.0)
        for ruim in ("abc", "1,000.00", "1.0000", "1.000.00"):
            with self.assertRaises(ValueError):
                n("valor_min", ruim)
        con = _db(self)
        _rodar(con, [("a", {"valor": 50.0, "titulo": "a"}), ("b", {"valor": 1500.0, "titulo": "b"})],
               fonte="tce_receitas")
        total = servidor.buscar_registros(con, {"fonte": "tce_receitas", "valor_min": "1.000,00"}, 50)[0]
        self.assertEqual(total, 1)
        with self.assertRaises(ValueError):
            servidor.buscar_registros(con, {"fonte": "tce_receitas", "valor_min": "1.000.00"}, 50)

    def test_datas_e_curingas(self):                                         # P2 e L12
        self.assertEqual(servidor.data_param("ate", "2026-05", fim=True), "2026-05-99")
        self.assertEqual(servidor.data_param("desde", "31/05/2026"), "2026-05-31")
        with self.assertRaises(ValueError):
            servidor.data_param("desde", "05/2026")
        con = _db(self)
        _rodar(con, [("a", {"titulo": "desconto 50% merenda", "data": "2026-05-20"}),
                     ("b", {"titulo": "desconto 500 merenda", "data": "2026-06-02"})], fonte="tce_receitas")
        self.assertEqual(servidor.buscar_registros(con, {"fonte": "tce_receitas", "q": "50%"}, 50)[0], 1)
        self.assertEqual(servidor.buscar_registros(con, {"fonte": "tce_receitas", "ate": "2026-05"}, 50)[0], 1)
        with self.assertRaises(ValueError):
            servidor.buscar_registros(con, {"q": "x" * 300}, 50)
        _, _, pag, _, _ = servidor.buscar_registros(con, {"pagina": "999999999999"}, 50)
        self.assertEqual(pag, servidor.PAGINA_MAX)


# ---------------------------------------------------------------- privacidade e segurança (L1, L10)

class TestPrivacidade(unittest.TestCase):
    def test_mascaramento(self):
        self.assertTrue(cpf_valido(CPF))
        self.assertFalse(cpf_valido("12345678900"))
        self.assertEqual(mascarar_texto(f"FULANO DE TAL {CPF}"), f"FULANO DE TAL {MASCARA}")
        self.assertEqual(mascarar_texto(f"NOME:{CPF_FMT} Assinado"), f"NOME:{MASCARA} Assinado")
        self.assertEqual(mascarar_texto(f"4,X {CPF},fim. CPF {CPF}."), f"4,X {MASCARA},fim. CPF {MASCARA}.")
        self.assertEqual(mascarar_texto(f"{CPF},5"), f"{CPF},5")     # parece decimal: o CSV e o JSON mascaram campo a campo
        self.assertEqual(mascarar_texto("fone 14998765432"), "fone 14998765432")      # não é CPF válido
        for intocado in ("46.634.218/0001-07", "46634218000107", f"a{CPF}b", f"{CPF}.0", f"1.{CPF}",
                         "https://x.gov/52998224725/", "R$ 52.998.224,72", f"{CPF},00", f"0,{CPF}"):
            self.assertEqual(mascarar_texto(intocado), intocado)
        self.assertEqual(mascarar_obj({"pessoa": f"X {CPF}", "link": f"https://a?id={CPF}", "valor": 52998224725.0}),
                         {"pessoa": f"X {MASCARA}", "link": f"https://a?id={CPF}", "valor": 52998224725.0})
        self.assertTrue(termo_e_cpf(CPF_FMT) and termo_e_cpf(CPF))
        self.assertFalse(termo_e_cpf("2026"))

    def test_coleta_grava_mascarado(self):
        con = _db(self)
        _rodar(con, [("x", {"pessoa": f"MEI {CPF}", "titulo": f"Pago a MEI {CPF}", "valor": 1.0})])
        r = con.execute("SELECT r.pessoa, r.titulo, r.busca, v.dados FROM registros r JOIN versoes v USING(hash)").fetchone()
        for campo in r:
            self.assertNotIn(CPF, campo)
        self.assertTrue(banco.verificar_cadeia(con, conferir_brutos=False)["ok"])

    def test_pncp_itens_mascaram_documento_de_pessoa_fisica(self):
        bruto = json.dumps([{"compra": {"anoCompra": 2024, "sequencialCompra": 56, "dataPublicacaoPncp": "2024-03-01"},
                             "item": {"numeroItem": 1, "temResultado": True, "descricao": "x"},
                             "resultados": [{"niFornecedor": CPF, "nomeRazaoSocialFornecedor": "PESSOA",
                                             "valorTotalHomologado": 10.0}]}]).encode()
        d = PNCPItens().limpar("2024-03", bruto)[0][1]
        self.assertEqual(d["fornecedor_documento"], MASCARA)

    def test_url_segura(self):                                               # L10
        u = servidor.url_segura
        self.assertEqual(u("https://pncp.gov.br/x"), "https://pncp.gov.br/x")
        self.assertEqual(u("/registro/1"), "/registro/1")
        for ruim in ("javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,x", "vbscript:x", "//evil.com", ""):
            self.assertIsNone(u(ruim))


# ---------------------------------------------------------------- fontes (C2, L4, L14, C9)

def _linha_fnde(data, valor):
    return (f"<tr><td>{data}</td><td>OB1</td><td>{valor}</td><td>1</td><td>CRECHE</td></tr>")


class TestFontes(unittest.TestCase):
    def test_pnae_recusa_linha_ilegivel(self):                               # C2
        txt = ("<table>" + _linha_fnde("01/JAN/2025", "100,00") + _linha_fnde("01/Feb/2025", "100,00") + "</table>").encode("latin-1")
        with self.assertRaisesRegex(ValueError, "ilegível"):
            FNDEPnae().limpar("2025", txt)
        with self.assertRaises(ValueError):
            FNDEPnate().limpar("2025", txt)
        sem_valor = ("<table>" + _linha_fnde("01/JAN/2025", "100,00") + _linha_fnde("05/MAR/2025", "") + "</table>").encode("latin-1")
        with self.assertRaises(ValueError):
            FNDEPnae().limpar("2025", sem_valor)
        boas = ("<table><tr><th>Data</th></tr>" + _linha_fnde("01/JAN/2025", "100,00") + _linha_fnde("01/fev/2025", "100,00")
                + "</table>").encode("latin-1")
        itens = dict(FNDEPnae().limpar("2025", boas))
        self.assertEqual(itens["2025-pnae_total"]["medida"], 200.0)
        self.assertEqual(itens["2025-pnae_total"]["ordens"], 2)
        self.assertEqual(len(ordens_fnde(boas.decode("latin-1"))), 2)

    def test_itens_pncp_somam_todos_os_resultados(self):                    # L4: compra 2024/56 item 116
        base = {"compra": {"anoCompra": 2024, "sequencialCompra": 56, "dataPublicacaoPncp": "2024-03-01"},
                "item": {"numeroItem": 116, "temResultado": True, "descricao": "x", "valorTotal": 20000.0}}
        res = {"nomeRazaoSocialFornecedor": "EMPRESA A", "niFornecedor": "11111111000111",
               "valorUnitarioHomologado": 7.891, "valorTotalHomologado": 7891.0}
        bruto = json.dumps([{**base, "resultados": [res, {**res, "nomeRazaoSocialFornecedor": "EMPRESA B"}]}]).encode()
        d = PNCPItens().limpar("2024-03", bruto)[0][1]
        self.assertEqual(d["valor_total_homologado"], 15782.0)
        self.assertEqual(d["valor"], 15782.0)
        self.assertEqual(d["resultados"], 2)
        self.assertEqual(d["pessoa"], "EMPRESA A / EMPRESA B")
        self.assertEqual(len(d["resultados_detalhe"]), 2)
        antigo = json.dumps([{**base, "resultado": res}]).encode()           # bruto do formato antigo
        self.assertEqual(PNCPItens().limpar("2024-03", antigo)[0][1]["valor_total_homologado"], 7891.0)
        sem_valor = json.dumps([{**base, "resultados": [res, {**res, "valorTotalHomologado": None}]}]).encode()
        self.assertIsNone(PNCPItens().limpar("2024-03", sem_valor)[0][1]["valor_total_homologado"])
        sem_res = json.dumps([{**base, "resultados": []}]).encode()
        d = PNCPItens().limpar("2024-03", sem_res)[0][1]
        self.assertTrue(d["resultado_indisponivel"])
        self.assertEqual(d["valor"], 20000.0)

    def test_datas_nao_sao_inventadas(self):                                 # L14 e P3
        bruto = json.dumps([{"id": 9, "categoria": "Concurso", "numero": 1, "ano": 2019,
                             "data_abertura": "0000-00-00", "data_cadastro": None}]).encode()
        d = dict(PrefeituraConcursos().limpar("2019", bruto))["2019-conc-9"]
        self.assertIsNone(d["data"])
        self.assertEqual(d["ano"], 2019)
        bruto = json.dumps({"tipo": "indicacoes", "ano": 2025, "itens": [
            {"id": "7", "cabecalho": "Indicação 1/2025", "tipo_ato": "Indicação", "data": None}]}).encode()
        d = dict(CamaraProposicoes().limpar("indicacoes-2025", bruto))
        item = next(iter(d.values()))
        self.assertIsNone(item["data"])
        self.assertEqual(item["ano"], 2025)
        bruto = json.dumps([{"compra": {"anoCompra": 2024, "sequencialCompra": 5}, "item": {"numeroItem": 1},
                             "resultados": []}]).encode()
        self.assertIsNone(PNCPItens().limpar("2024-03", bruto)[0][1]["data"])

    def test_painel_de_obras_confere_quantidade_e_largura(self):            # C9
        f = TCEObras()
        linha = ["Taquarituba", "Paralisada", "Municipal", 10.0, "X", "1", "PREF", 2024, "obra"]
        tab = lambda linhas, total: json.dumps({"periodo": 1, "data_base": "01/10/2026", "tabela": {
            "metadata": [{"colName": c} for c in f.COLUNAS], "resultset": linhas,
            "queryInfo": {"totalRows": str(total)}}}).encode()
        self.assertEqual(len(f.limpar("atual", tab([linha], 1))), 1)
        with self.assertRaisesRegex(ValueError, "anunciou 2"):
            f.limpar("atual", tab([linha], 2))
        with self.assertRaisesRegex(ValueError, "colunas"):
            f.limpar("atual", tab([linha[:5]], 1))


# ---------------------------------------------------------------- painéis (C5, L8, L9, L13)

def _add(con, fonte, chave, escopo, dados):
    texto = json.dumps(dados, ensure_ascii=False, sort_keys=True)
    h = banco.sha256(texto)
    con.execute("INSERT OR IGNORE INTO versoes VALUES (?, ?)", (h, texto))
    con.execute("INSERT INTO registros(fonte, chave, escopo, hash, data, valor, orgao, pessoa, titulo, busca, "
                "primeira_execucao, ultima_execucao, alterado_em) VALUES (?,?,?,?,?,?,?,?,?,'',1,1,'')",
                (fonte, chave, escopo, h, dados.get("data"), dados.get("valor"), dados.get("orgao"),
                 dados.get("pessoa"), dados.get("titulo")))


class TestPaineis(unittest.TestCase):
    def test_compras_separa_orgaos_e_nao_transforma_ausente_em_zero(self):  # C5
        con = _db(self)
        doc = "11.111.111/0001-11"
        _add(con, "pncp_contratos", "CT", "2025", {"data": "2025-02-01", "ano_contrato": 2025, "pessoa": "EMPRESA A",
                                                   "fornecedor_tipo": "PJ", "fornecedor_documento": doc,
                                                   "valor_global": 500.0, "controle_pncp": "CT", "titulo": "c"})
        for org, v in (("PREFEITURA MUNICIPAL DE TAQUARITUBA", 100.0), ("CÂMARA MUNICIPAL DE TAQUARITUBA", 40.0)):
            _add(con, "tce_despesas", org, "2025-03", {"data": "2025-03-01", "valor": v, "evento": "Valor Pago",
                                                       "orgao": org, "fornecedor_documento": doc, "titulo": "p"})
        for chave, hom in (("L1", None), ("L2", None)):
            _add(con, "pncp_licitacoes", chave, "2025", {"data": "2025-01-05", "ano": 2025, "valor_homologado": hom,
                                                         "valor_estimado": None, "controle_pncp": chave, "titulo": chave})
        r = compras(con, "2025")
        f = r["fornecedores"][0]
        self.assertEqual((f["pago_tce"], f["pago_tce_outros_orgaos"]), (100.0, 40.0))
        s = next(x for x in r["serie"] if x["ano"] == "2025")
        self.assertIsNone(s["valor_homologado"])
        self.assertEqual(s["licitacoes_sem_homologado"], 2)
        _add(con, "pncp_licitacoes", "L3", "2025", {"data": "2025-01-05", "ano": 2025, "valor_homologado": 80.0,
                                                    "controle_pncp": "L3", "titulo": "L3"})
        s = next(x for x in compras(con, "2025")["serie"] if x["ano"] == "2025")
        self.assertEqual((s["valor_homologado"], s["licitacoes_sem_homologado"]), (80.0, 2))
        self.assertIn("apenas por fornecedor e ano", r["metodo"])

    def test_aditivo_conta_no_ano_do_termo(self):                            # L8
        con = _db(self)
        _add(con, "pncp_aditivos", "CT#T1", "2025", {"data": "2026-06-25", "controle_contrato": "CT",
                                                     "valor_acrescido": 925136.43, "titulo": "a"})
        r = compras(con, "2026")
        serie = {x["ano"]: x for x in r["serie"]}
        self.assertEqual(serie["2026"]["aditivos"], 1)
        self.assertEqual(serie["2026"]["valor_acrescido"], 925136.43)
        self.assertNotIn("2025", serie)
        self.assertEqual(r["conciliacao_portal"]["pncp_aditivos"], 1)

    def test_vigencia_invertida_alerta_e_um_dia_nao(self):                   # L13
        con = _db(self)
        for chave, ini, fim in (("A", "2026-08-21", "2026-08-21"), ("B", "2026-08-21", "2026-08-20")):
            _add(con, "pncp_contratos", chave, "2026", {"data": "2026-08-01", "ano_contrato": 2026, "pessoa": chave,
                                                        "vigencia_inicio": ini, "vigencia_fim": fim,
                                                        "controle_pncp": chave, "titulo": chave})
        tipos = compras(con, "2026")["alertas_por_tipo"]
        self.assertEqual(tipos.get("vigencia_invertida"), 1)
        self.assertNotIn("vigencia_zero", tipos)

    def test_itens_que_nao_fecham_com_a_licitacao(self):                     # L4 (conciliação)
        con = _db(self)
        _add(con, "pncp_licitacoes", "L", "2024", {"data": "2024-03-01", "ano": 2024, "valor_homologado": 15782.0,
                                                   "link": "https://pncp.gov.br/app/editais/46634218000107/2024/56", "titulo": "L"})
        _add(con, "pncp_itens", "2024-56-116", "2024-03", {"data": "2024-03-01", "ano": 2024, "ano_compra": 2024,
                                                           "sequencial_compra": 56, "valor_total_homologado": 7891.0,
                                                           "titulo": "i"})
        ir = compras(con, "2024")["itens_resumo"]
        self.assertEqual(ir["compras_que_nao_fecham"][0]["diferenca"], 7891.0)

    def test_emenda_sem_valor_nao_vira_zero(self):                           # L9
        con = _db(self)
        for chave, v in (("e1", 100.0), ("e2", None)):
            _add(con, "cgu_emendas", chave, "historico", {"data": "2025-05-01", "valor": v, "pessoa": "DEP X", "titulo": chave})
        em = temas(con, "2025")["emendas_federais"]
        self.assertIsNone(em["total_pago"])
        self.assertEqual((em["total_conhecido"], em["registros_sem_valor"], em["total_parcial"]), (100.0, 1, True))
        self.assertIsNone(em["por_autor"][0]["valor"])


# ---------------------------------------------------------------- site e API de ponta a ponta

class TestSiteDePontaAPonta(unittest.TestCase):
    """Sobe o servidor de verdade numa porta livre, com banco numa pasta temporária."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        pasta = Path(cls.tmp.name)
        cls.patches = [mock.patch.object(banco, "PASTA_DADOS", pasta),
                       mock.patch.object(banco, "ARQUIVO_BANCO", pasta / "acervo.db")]
        for p in cls.patches:
            p.start()
        con = banco.conectar()
        _tce(con)
        coletar.executar_fonte(con, Falsa([("p1", {"data": "2026-02-01", "valor": 10.0, "titulo": "Contrato MEI",
                                                    "pessoa": f"MEI {CPF}"}),
                                           ("p2", {"data": "2026-02-02", "valor": 20.0, "titulo": "Com link estranho",
                                                   "sistema_origem": "javascript:alert(1)",
                                                   "link": "https://pncp.gov.br/app/x"})], "pncp_licitacoes"), ["2026"])
        # Versão antiga gravada sem máscara (como as que já estão no banco de produção)
        texto = banco.canonico({"titulo": f"Antigo {CPF}", "pessoa": f"ANTIGO {CPF}", "valor": 5.0, "data": "2025-01-01"})
        h = banco.sha256(texto)
        con.execute("INSERT INTO versoes VALUES (?, ?)", (h, texto))
        con.execute("UPDATE registros SET hash=?, pessoa=?, titulo=?, valor=5.0, data='2025-01-01', busca=? WHERE chave='p1'",
                    (h, f"ANTIGO {CPF}", f"Antigo {CPF}", f"antigo {CPF}"))
        con.commit()
        cls.id_p1 = con.execute("SELECT id FROM registros WHERE chave='p1'").fetchone()[0]
        cls.id_p2 = con.execute("SELECT id FROM registros WHERE chave='p2'").fetchone()[0]
        con.close()
        cls.srv = servidor.ThreadingHTTPServer(("127.0.0.1", 0), servidor.Manipulador)
        cls.srv.daemon_threads = True
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def get(self, caminho):
        try:
            with urllib.request.urlopen(self.base + caminho, timeout=20) as r:
                return r.status, r.headers, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode("utf-8")

    def test_paginas_renderizam_sem_cpf(self):
        for c in ("/", "/painel", "/temas", "/servicos", "/compras", "/regiao", "/busca", "/sobre", "/atualizacoes",
                  "/fonte/tce_despesas", "/fonte/tce_despesas?evento=Valor+Pago", f"/registro/{self.id_p1}",
                  "/llms.txt", "/sitemap.xml", "/atualizacoes/1"):
            st, h, corpo = self.get(c)
            self.assertEqual(st, 200, c)
            self.assertNotIn(CPF, corpo, c)
        st, h, corpo = self.get(f"/registro/{self.id_p1}")
        self.assertIn(MASCARA, corpo)
        self.assertIn("Como citar", corpo)
        st, h, corpo = self.get(f"/registro/{self.id_p2}")
        self.assertNotIn('href="javascript', corpo)
        self.assertIn("javascript:alert(1)", corpo)          # aparece como texto, sem link
        self.assertIn('href="https://pncp.gov.br/app/x"', corpo)
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")

    def test_busca_e_downloads_mesma_pagina_com_prefixo(self):
        with mock.patch.object(servidor, "POR_PAGINA", 1):
            status, _, corpo = self.get("/transparencia/busca?fonte=pncp_licitacoes&pagina=2&ordem=-valor&valor_max=25")
            self.assertEqual(status, 200)
            ids = re.findall(r'href="/transparencia/registro/(\d+)"', corpo)
            self.assertEqual(ids, [str(self.id_p1)])
            links = re.findall(r'href="(/transparencia/api/registros\?[^"]+)"', corpo)
            self.assertEqual(len(links), 2)
            for link in links:
                st, cabecalho, dados = self.get(html.unescape(link))
                self.assertEqual(st, 200)
                if "formato=csv" in link:
                    self.assertIn("text/csv", cabecalho["Content-Type"])
                    linhas = csv.DictReader(io.StringIO(dados.lstrip("\ufeff")))
                else:
                    self.assertIn("application/json", cabecalho["Content-Type"])
                    linhas = json.loads(dados)["registros"]
                self.assertEqual([str(r["id"]) for r in linhas], ids)
                self.assertNotIn(CPF, dados)

    def test_removidos_invalido_nao_amplia_consulta(self):
        for rota in ("/busca?", "/api/registros?", "/api/registros?formato=csv&", "/api/resumo?"):
            with self.subTest(rota=rota):
                st, _, corpo = self.get(rota + "removidos=false")
                self.assertEqual(st, 400)
                self.assertIn("removidos=0", corpo)

    def test_json_e_csv_sem_cpf(self):
        for c in ("/api/registros?fonte=pncp_licitacoes", f"/api/registros/{self.id_p1}",
                  "/api/resumo?fonte=pncp_licitacoes&agrupar=pessoa", "/api/registros?fonte=pncp_licitacoes&formato=csv",
                  "/api/execucoes", "/api/execucoes/1"):
            st, _, corpo = self.get(c)
            self.assertEqual(st, 200, c)
            self.assertNotIn(CPF, corpo, c)
        st, _, corpo = self.get(f"/api/registros/{self.id_p1}")
        j = json.loads(corpo)
        self.assertIn("citacao", j)
        self.assertIn(MASCARA, j["dados"]["pessoa"])

    def test_busca_por_cpf_e_recusada(self):
        for q in (f"q={CPF}", f"q={CPF_FMT}", f"pessoa={CPF}"):
            st, _, corpo = self.get(f"/api/registros?{q}")
            self.assertEqual(st, 400, q)
            self.assertIn("CPF", json.loads(corpo)["erro"])

    def test_json_das_somas(self):
        st, _, corpo = self.get("/api/registros?fonte=tce_despesas")
        j = json.loads(corpo)
        self.assertIsNone(j["soma_valor"])
        self.assertTrue(j["soma_aviso"])
        j = json.loads(self.get("/api/registros?fonte=tce_despesas&evento=Valor+Pago")[2])
        self.assertEqual(j["soma_valor"], 100.0)
        st, _, corpo = self.get("/api/registros?fonte=tce_despesas&valor_min=abc")
        self.assertEqual(st, 400)
        self.assertIn("valor_min", json.loads(corpo)["erro"])

    def test_auditoria_cache_e_selo(self):
        servidor._AUDITORIA.update(chave=None)
        j1 = json.loads(self.get("/api/auditoria/verificar")[2])
        self.assertIn("registros_conferidos", j1)
        self.assertFalse(j1["ok"])                       # a versão antiga injetada acima não tem evento próprio
        j2 = json.loads(self.get("/api/auditoria/verificar")[2])
        self.assertEqual(j1["verificado_em"], j2["verificado_em"])       # reaproveitado
        selo = json.loads(self.get("/api/auditoria/selo")[2])
        self.assertEqual(len(selo["execucao"]["hash"]), 64)
        # Com uma verificação rodando, o pedido não espera na fila: leva o último resultado ou 503.
        with servidor._AUDITORIA_TRAVA:
            j3 = json.loads(self.get("/api/auditoria/verificar")[2])
            self.assertTrue(j3["em_andamento"])
            self.assertEqual(j3["verificado_em"], j1["verificado_em"])
            guardado = servidor._AUDITORIA["resultado"]
            servidor._AUDITORIA["resultado"] = None
            try:
                self.assertEqual(self.get("/api/auditoria/verificar")[0], 503)
            finally:
                servidor._AUDITORIA["resultado"] = guardado

    def test_checar_site(self):                                              # C8, L11
        self.assertEqual(checar_site.conferir(self.base), [])
        self.assertEqual(checar_site.main(["--base", self.base, "--tentativas", "1"]), 0)
        self.assertTrue(checar_site.conferir("http://127.0.0.1:9", timeout=2))
        self.assertTrue(checar_site.conferir("http://127.0.0.1:9", timeout=2, vivo=True))

    def test_servidor_ocupado_responde_503(self):                            # L12
        presos = 0
        # Espera as threads dos testes anteriores devolverem a vaga (a resposta chega antes do release).
        for _ in range(servidor.PEDIDOS_SIMULTANEOS):
            self.assertTrue(servidor.VAGAS.acquire(timeout=10))
            presos += 1
        try:
            with mock.patch.object(servidor, "ESPERA_VAGA_S", 0.1):
                st, _, _ = self.get("/api")
                self.assertEqual(st, 503)
                self.assertEqual(checar_site.conferir(self.base, vivo=True), [])     # ocupado conta como vivo
        finally:
            for _ in range(presos):
                servidor.VAGAS.release()


if __name__ == "__main__":
    unittest.main()
