"""Testes dos gráficos em SVG, da conferência de formato na coleta e da situação das fontes."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest import mock

from acervo import banco, coletar, graficos, servidor
from acervo.painel import serie_anual
from acervo.saude import prazos, saude


def _db(teste):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(banco.ESQUEMA)
    teste.addCleanup(con.close)
    return con


class Falsa:
    id = "falsa"

    def __init__(self, itens):
        self.itens = itens

    def baixar(self, escopo):
        return b"{}"

    def limpar(self, escopo, bruto):
        return self.itens


def _rodar(con, itens, **kw):
    with mock.patch.object(coletar, "guardar_bruto", return_value="x"):
        return coletar.executar_fonte(con, Falsa(itens), ["2026"], **kw)


def _itens(n, prefixo="k", **campos):
    return [(f"{prefixo}{i}", {"titulo": f"Item {i}", "data": "2026-01-02", "valor": 10.0 + i, **campos}) for i in range(n)]


class TestGraficos(unittest.TestCase):
    def test_sem_dados_nao_desenha(self):
        self.assertEqual(graficos.colunas([], []), "")
        self.assertEqual(graficos.colunas(["2024", "2025"], [("a", [None, 5])]), "")
        self.assertEqual(graficos.colunas(["2024", "2025"], [("a", [0, 0])]), "")

    def test_lacuna_nao_vira_coluna(self):
        g = graficos.colunas(["2023", "2024", "2025"], [("a", [10, None, 30])], tabela=True)
        self.assertEqual(g.count("<path"), 2)
        self.assertIn("sem dado", g)
        self.assertIn("2023 · 10", g)

    def test_duas_series_tem_legenda_e_valor_exato(self):
        g = graficos.colunas(["2024", "2025"], [("Receita", [1500000.5, 2e6]), ("Pago", [1e6, 1.2e6])], dinheiro=True)
        self.assertEqual(g.count("<path"), 4)
        self.assertEqual(g.count('class="leg"'), 2)
        self.assertIn("2024 · Receita · R$ 1.500.000,50", g)
        self.assertIn("R$ 2,0 mi", g)

    def test_negativo_e_escape(self):
        g = graficos.colunas(["<a>", "b"], [("x", [-5, 5])], legenda="a & b")
        self.assertIn("&lt;a&gt;", g)
        self.assertIn("a &amp; b", g)
        self.assertNotIn("<a>", g)

    def test_eixo_inteiro(self):
        g = graficos.colunas(["a", "b"], [("x", [1, 2])], inteiro=True)
        self.assertNotIn("0,5", g)


class TestSerieAnual(unittest.TestCase):
    def test_so_anos_completos(self):
        con = _db(self)
        n = 0
        for ano, meses in (("2024", 12), ("2025", 10)):
            for m in range(1, meses + 1):
                for fonte, dados in (("tce_receitas", {}), ("tce_despesas", {"evento": "Valor Pago"}),
                                     ("tce_despesas", {"evento": "Empenhado"})):
                    n += 1
                    texto = json.dumps({**dados, "n": n})
                    con.execute("INSERT INTO versoes VALUES (?,?)", (str(n), texto))
                    con.execute("INSERT INTO registros(fonte, chave, escopo, hash, valor, busca, primeira_execucao, "
                                "ultima_execucao, alterado_em) VALUES (?,?,?,?,?,'',1,1,'x')",
                                (fonte, str(n), f"{ano}-{m:02d}", str(n), 100.0))
        completos, incompletos = serie_anual(con)
        self.assertEqual(completos, [{"ano": "2024", "receita": 1200.0, "pago": 1200.0}])
        self.assertEqual(incompletos, {"2025": 10})


class TestConferencia(unittest.TestCase):
    def test_primeira_coleta_e_mudanca_normal_passam(self):
        con = _db(self)
        self.assertEqual(_rodar(con, _itens(20)), "ok")
        mudou = _itens(21)
        mudou[0][1]["valor"] = 999.0
        self.assertEqual(_rodar(con, mudou), "ok")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros").fetchone()[0], 21)
        self.assertEqual(con.execute("SELECT valor FROM registros WHERE chave='k0'").fetchone()[0], 999.0)

    def test_campos_que_somem_em_massa_recusam_o_periodo(self):
        con = _db(self)
        _rodar(con, _itens(20))
        quebrado = _itens(20)
        for _, d in quebrado:
            d["titulo"] = ""
        self.assertEqual(_rodar(con, quebrado), "alerta")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros WHERE titulo LIKE 'Item%'").fetchone()[0], 20)
        e = con.execute("SELECT * FROM execucoes ORDER BY id DESC").fetchone()
        self.assertIn("não gravada por segurança", e["mensagem"])
        self.assertIn("titulo", e["mensagem"])
        self.assertEqual(e["alterados"], 0)
        # recusado conta como pendente, para o deploy repetir depois do conserto
        self.assertEqual(coletar.escopos_pendentes(con, "falsa"), ["2026"])
        # a cadeia de auditoria segue íntegra com a coleta recusada registrada
        self.assertTrue(banco.verificar_cadeia(con, conferir_brutos=False)["ok"])

    def test_poucos_itens_sem_campo_passam(self):
        con = _db(self)
        _rodar(con, _itens(20))
        parcial = _itens(20)
        for _, d in parcial[:5]:
            d["titulo"] = ""
        self.assertEqual(_rodar(con, parcial), "ok")

    def test_chaves_trocadas_recusam_o_periodo(self):
        con = _db(self)
        _rodar(con, _itens(20))
        self.assertEqual(_rodar(con, _itens(20, prefixo="novo")), "alerta")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros").fetchone()[0], 20)

    def test_forcar_grava(self):
        con = _db(self)
        _rodar(con, _itens(20))
        quebrado = _itens(20)
        for _, d in quebrado:
            d["titulo"] = ""
        self.assertEqual(_rodar(con, quebrado, forcar=True), "ok")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM registros WHERE titulo=''").fetchone()[0], 20)


class TestSaude(unittest.TestCase):
    def test_competencia_separa_periodo_da_data_de_coleta(self):
        con = _db(self)
        con.execute("INSERT INTO versoes VALUES ('v','{}')")
        for i, (fonte, escopo, data, removido) in enumerate([
                ("tce_despesas", "2026-10", "2026-09-30", 0),
                ("tce_despesas", "2026-11", "2026-11-15", 1),
                ("sus_atendimentos", "2026", "2026-09-01", 0),
                ("prefeitura_cargos", "2026-11", "2026-11-01", 0),
                ("camara_cargos", "2026-13", "2026-11-01", 0)]):
            con.execute("INSERT INTO registros(fonte,chave,escopo,hash,data,removido,titulo,busca,"
                        "primeira_execucao,ultima_execucao,alterado_em) VALUES (?,?,?,'v',?,?,'','',1,1,'x')",
                        (fonte, str(i), escopo, data, removido))
        self._exec(con, "tce_despesas", "ok", "2026-12-19T05:40:00+00:00")
        d = saude(con, dt.datetime(2026, 12, 19, 12, tzinfo=dt.timezone.utc))
        fontes = {x["id"]: x for x in d["fontes"]}
        self.assertEqual(fontes["tce_despesas"]["estado"], "ok")
        self.assertEqual(fontes["tce_despesas"]["ultima_competencia"], "2026-10")
        self.assertEqual(fontes["sus_atendimentos"]["ultima_competencia"], "2026-09")
        self.assertEqual(fontes["prefeitura_cargos"]["ultima_competencia"], "2026-11")
        self.assertIsNone(fontes["camara_cargos"]["ultima_competencia"])
        self.assertIsNone(fontes["tce_receitas"]["ultima_competencia"])
        self.assertNotIn("ultima_competencia", fontes["pncp_atas"])
        for pagina in (servidor.html_saude(d), servidor.aviso_saude(con, "tce_despesas")):
            self.assertIn("10/2026", pagina)
        self.assertIn("09/2026", servidor.html_saude(d))
        self.assertIn("10/2026", servidor.html_saude({"fontes": [fontes["tce_despesas"]]}))

    def _exec(self, con, fonte, status, inicio, mensagem=None):
        con.execute("INSERT INTO execucoes(fonte, escopos, inicio, fim, status, mensagem, hash_eventos, hash_anterior, hash) "
                    "VALUES (?,?,?,?,?,?,'','','')", (fonte, "[]", inicio, inicio, status, mensagem))

    def test_prazos_vem_do_agendamento(self):
        p = prazos("15 */3 * * * $DIR/coletar.sh --fontes a,b\n10 4 * * 1  $DIR/coletar.sh --fontes c\n"
                   "20 2 8 * * $DIR/coletar.sh --fontes d\n30 3 * * 0  $DIR/coletar.sh --verificar\n")
        self.assertEqual(p, {"a": 3, "b": 3, "c": 10, "d": 40})

    def test_toda_fonte_agendada_existe_e_toda_fonte_tem_agenda(self):
        from acervo.fontes import FONTES
        self.assertEqual(set(prazos()), set(FONTES) - {"itai_diario", "itai_licitacoes"})
        self.assertEqual(set(prazos()), {f["id"] for f in saude(_db(self))["fontes"]})

    def test_estados(self):
        con = _db(self)
        agora = dt.datetime(2026, 12, 16, 12, tzinfo=dt.timezone.utc)
        self._exec(con, "tce_despesas", "ok", "2026-12-16T05:40:00+00:00")
        self._exec(con, "tce_receitas", "ok", "2026-12-01T05:40:00+00:00")
        self._exec(con, "pncp_atas", "ok", "2026-12-15T05:40:00+00:00")
        self._exec(con, "pncp_atas", "erro", "2026-12-16T05:40:00+00:00", "2026: HTTP 500")
        self._exec(con, "tce_iegm", "alerta", "2026-12-16T05:40:00+00:00", "2025: coleta não gravada por segurança: x")
        d = saude(con, agora)
        e = {x["id"]: x for x in d["fontes"]}
        self.assertEqual(e["tce_despesas"]["estado"], "ok")
        self.assertEqual(e["tce_receitas"]["estado"], "atrasada")
        self.assertEqual(e["pncp_atas"]["estado"], "falhou")
        self.assertEqual(e["pncp_atas"]["ultima_coleta_boa"], "2026-12-15T05:40:00+00:00")
        self.assertEqual(e["tce_iegm"]["estado"], "atenção")
        self.assertEqual(e["sus_cnes"]["estado"], "sem coleta")
        self.assertFalse(d["tudo_em_dia"])
        pagina = servidor.html_saude(d)
        self.assertIn("HTTP 500", pagina)
        aviso = servidor.aviso_saude(con, "tce_despesas")
        self.assertEqual(aviso, "")


if __name__ == "__main__":
    unittest.main()


class TestBuscaSoTaquarituba(unittest.TestCase):
    def test_busca_geral_exclui_vizinhos(self):
        con = _db(self)
        for i, fonte in enumerate(("tce_despesas", "itai_diario", "itai_licitacoes", "regiao")):
            con.execute("INSERT INTO versoes VALUES (?, '{}')", (str(i),))
            con.execute("INSERT INTO registros(fonte, chave, escopo, hash, titulo, busca, primeira_execucao, "
                        "ultima_execucao, alterado_em) VALUES (?,?,?,?,?,'obra',1,1,'x')",
                        (fonte, "3521804-x" if fonte == "regiao" else "k", "2026", str(i), fonte))
        self.assertEqual([r["fonte"] for r in servidor.buscar_registros(con, {"q": "obra"}, 50)[3]], ["tce_despesas"])
        for fonte in ("itai_diario", "regiao"):
            self.assertEqual([r["fonte"] for r in servidor.buscar_registros(con, {"fonte": fonte}, 50)[3]], [fonte])
        self.assertEqual(servidor.resumo(con, {"agrupar": "escopo"})["grupos"][0]["itens"], 1)
        pagina = servidor.html_busca(con, {"fonte": "itai_diario", "q": "obra"})
        self.assertIn("tce_despesas", pagina)
        self.assertNotIn('value="itai_diario"', pagina)
        self.assertNotIn('value="regiao"', pagina)
        self.assertIn('value="itai_diario"', servidor.html_fonte(con, "itai_diario", {}))


class TestEstaticos(unittest.TestCase):
    def test_arquivos_da_lista_existem_e_tem_credito(self):
        for nome in servidor.ESTATICOS:
            self.assertTrue((servidor.PASTA_ESTATICA / nome).is_file(), nome)
        sobre = servidor.html_sobre("")
        for nome, credito, url in servidor.IMAGENS:
            self.assertIn(url, sobre)
        self.assertIn("CC BY 2.5", servidor.html_inicio(_db(self), {}))
