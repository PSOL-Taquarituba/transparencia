import json
import sqlite3
import unittest

from acervo.fontes import IBGECidade
from acervo.painel import painel
from acervo.servidor import html_painel


class TestPainel(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.executescript("""
            CREATE TABLE registros(id INTEGER PRIMARY KEY, hash, fonte, escopo, data, valor, orgao, removido);
            CREATE TABLE versoes(hash, dados);
        """)

    def incluir(self, mes, valor, evento=None, removido=0):
        fonte = "tce_despesas" if evento else "tce_receitas"
        h = self.con.execute("INSERT INTO versoes VALUES(NULL,?)",
                             (json.dumps({"evento": evento}),)).lastrowid
        self.con.execute("UPDATE versoes SET hash=rowid WHERE rowid=?", (h,))
        self.con.execute("INSERT INTO registros VALUES(NULL,?,?,?,?,?,?,?)",
                         (h, fonte, mes, mes+"-01", valor, "Prefeitura", removido))

    def test_intersecao(self):
        self.incluir("2025-01", 10)
        self.incluir("2025-01", 5, "Valor Pago")
        self.incluir("2026-01", 15)
        self.incluir("2026-01", -3)
        self.incluir("2026-01", 10, "Valor Pago")
        self.incluir("2026-01", 10, "Valor Liquidado")
        self.incluir("2026-01", 50, "Valor Pago", 1)
        self.incluir("2026-02", 20)
        self.incluir("2026-02", 3, "Valor Pago")
        self.incluir("2026-03", 30)
        d = painel(self.con)
        self.assertEqual(d["totais"]["pago"], 13)
        self.assertEqual(d["totais"]["receita"], 32)
        self.assertIsNone(d["totais"]["pago_por_habitante"])
        self.assertEqual(d["comparacao_nominal"]["pago"]["variacao_pct"], 100)
        self.assertIn("evento=Valor+Pago", html_painel(d))
        self.assertIn("Meses incluídos · 01/2026, 02/2026.", html_painel(d))
        self.assertEqual(d["meses"][2]["situacao"], {"receita": "disponivel", "pago": "sem_registros"})

    def test_lacunas(self):
        self.incluir("2025-01", None)
        self.incluir("2025-01", 0, "Valor Pago")
        d = painel(self.con)
        self.assertIsNone(d["totais"])
        self.assertEqual(d["meses"][0]["pago"], 0)
        self.assertEqual(d["serie_anual_anos_incompletos"], {"2025": 0})
        self.assertEqual(d["meses"][0]["situacao"], {"receita": "valor_ausente", "pago": "disponivel"})
        self.assertEqual(d["meses"][1]["situacao"]["receita"], "sem_registros")
        texto = html_painel(d)
        self.assertIn("há registros sem valor informado", texto)
        self.assertIn("sem registros no acervo", texto)
        self.assertIn("R$ 0,00", texto)
        with self.assertRaises(ValueError):
            painel(self.con, "ano")

    def test_mes_invalido_nao_completa_ano(self):
        for numero in (*range(1, 12), 13):
            mes = f"2025-{numero:02d}"
            self.incluir(mes, 10)
            self.incluir(mes, 5, "Valor Pago")
        d = painel(self.con, "2025")
        self.assertEqual(d["serie_anual"], [])
        self.assertEqual(d["serie_anual_anos_incompletos"], {"2025": 11})
        self.assertEqual(len(d["meses_comuns"]), 11)

    def test_pib(self):
        local = {"localidade": {"id": "3553807"}, "serie": {"2023": "123"}}
        dados = [{"id": "37", "unidade": "Mil Reais", "resultados": [{"series": [local]}]}]
        _, registro = IBGECidade().limpar("pib", json.dumps(dados))[0]
        self.assertEqual(registro["medida"], 123000)
        self.assertIsNone(registro["valor"])
        local["localidade"]["id"] = "0"
        with self.assertRaises(ValueError):
            IBGECidade().limpar("pib", json.dumps(dados))

    def test_repasses(self):
        from acervo.painel import repasses
        for codigo, valor in [("17115100", 12), ("17115100", -2), ("17135000", 5),
                              ("17235000", 50), ("17145000", 3)]:
            self.incluir("2025-01", valor)
            self.con.execute("UPDATE versoes SET dados=? WHERE rowid=(SELECT max(rowid) FROM versoes)",
                             (json.dumps({"alinea": codigo + " - teste"}),))
        dados = repasses(self.con, "2025")["totais"]
        self.assertEqual(dados["total"], {"entradas": 20, "negativos": -2, "liquido": 18})
        self.assertEqual(dados["fpm"]["liquido"], 10)
        self.assertEqual(dados["fnde"]["entradas"], 3)
        self.assertEqual(dados["sus"]["entradas"], 5)

    def test_dca_incompleta(self):
        from acervo.fontes import ContasAnuais
        for paginada in (False, True):
            with self.assertRaises(ValueError):
                ContasAnuais().limpar("2025", json.dumps({"hasMore": paginada, "count": 0, "items": []}))

    def test_temas_sem_contas(self):
        from acervo.temas import temas
        from acervo.servidor import html_temas
        self.con.execute("ALTER TABLE registros ADD COLUMN chave TEXT")
        d = temas(self.con)
        self.assertIsNone(d["grupos"]["saude"]["valor"])
        self.assertIsNone(d["esgotamento"])
        self.assertIn("Sem declaração", html_temas(d))
