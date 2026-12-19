"""Publicação de análises com o mesmo banco e servidor usados no deploy."""
import contextlib
import datetime as dt
import hashlib
import io
import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from acervo import analises, banco, consultas, prontos, publico, servidor
from test_dados import _cenario, _rodar, HOJE, CPF


class TestProntos(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        raiz = Path(tmp.name)
        for campo, valor in (("PASTA_DADOS", raiz), ("ARQUIVO_BANCO", raiz/"acervo.db")):
            troca = patch.object(banco, campo, valor)
            troca.start()
            cls.addClassCleanup(troca.stop)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.closing(banco.conectar()) as c:
            _cenario(c)
            _rodar(c, "tce_despesas", [
                (str(i), dict(data="2025-01-15", evento=evento, pessoa=nome, orgao="Prefeitura",
                              fornecedor_documento=doc, valor=v))
                for i, (nome, doc, evento, v) in enumerate([
                    ("JADE", "22.222.222/0001-22", "Valor Pago", 125.35),
                    ("JADE", "22.222.222/0001-22", "Valor Pago", -5.35),
                    ("JADE", "22.222.222/0001-22", "Empenhado", 999),
                    ("Outro", "33.333.333/0001-33", "Valor Pago", 30),
                    ("FULANO", CPF, "Valor Pago", 50)])], "2025-01")
            _rodar(c, "tesouro_fiscal", [(k, dict(data="2025-12-31", indicador=k, medida=v, ano=2025,
                periodo_referencia="6B", unidade="BRL")) for k, v in [
                    ("loa_dotacao_atualizada", 400), ("rreo_despesa_paga", 200)]])
            _rodar(c, "pncp_itens", [(str(i), dict(ano_compra=2024, sequencial_compra=5, numero_item=i,
                descricao="Arroz   branco", unidade_medida=un, valor_unitario_homologado=v,
                tem_resultado=True, fornecedor_documento="22.222.222/0001-22", pessoa="JADE"))
                for i, (un, v) in enumerate([("kg", 4), ("KG", 6), ("pacote", 11)])], "2024")
            publico.gerar(hoje=HOJE, com_analises=True)
        srv = servidor.ThreadingHTTPServer(("127.0.0.1", 0), servidor.Manipulador)
        cls.base = f"http://127.0.0.1:{srv.server_port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(srv.server_close)
        cls.addClassCleanup(srv.shutdown)

    def get(self, rota):
        with urllib.request.urlopen(self.base + rota, timeout=5) as r:
            dados = r.read()
            self.assertNotIn(CPF.encode(), dados)
            return dados, r.headers

    def api(self, consulta):
        return json.loads(self.get("/api/pronto/" + consulta)[0])

    def test_publicacao_so_reaproveita_pacote_completo(self):
        self.assertTrue(publico.publicacao_atual(HOJE))
        self.assertFalse(publico.publicacao_atual(HOJE + dt.timedelta(days=1)))
        with tempfile.TemporaryDirectory() as tmp:
            raiz = Path(tmp)
            arquivos = [publico.NOME_ARQUIVO, publico.NOME_ARQUIVO + ".gz",
                        prontos.BANCO, prontos.PACOTE, "meta.json"]
            for nome in arquivos:
                shutil.copyfile(publico.pasta() / nome, raiz / nome)
            with patch.object(publico, "pasta", return_value=raiz):
                self.assertTrue(publico.publicacao_atual(HOJE))
                for nome in arquivos:
                    with self.subTest(nome=nome):
                        p = raiz / nome
                        original = p.read_bytes()
                        p.unlink()
                        self.assertFalse(publico.publicacao_atual(HOJE))
                        p.write_bytes(original[:10])
                        self.assertFalse(publico.publicacao_atual(HOJE))
                        p.write_bytes(original)
                meta = json.loads((raiz / "meta.json").read_text(encoding="utf-8"))
                meta["execucao_id"] += 1
                (raiz / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
                self.assertFalse(publico.publicacao_atual(HOJE))

    def test_publicacao_detecta_evento_novo(self):
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.closing(banco.conectar(somente_leitura=True)) as original, \
                 patch.object(banco, "ARQUIVO_BANCO", Path(tmp)/"teste.db"), \
                 contextlib.closing(banco.conectar()) as copia:
                original.backup(copia)
                self.assertTrue(publico.publicacao_atual(HOJE))
                _rodar(copia, "tce_receitas", [("receita", dict(data="2025-02-10", valor=40))], "2025-02")
                self.assertFalse(publico.publicacao_atual(HOJE))

    def test_tabelas_com_nome_foco_e_cabecalhos(self):
        for rota in ("pagamentos?ano=2025", "servicos", "regiao", "ficha?id=L5"):
            with self.subTest(rota=rota):
                pagina = self.get("/transparencia/" + rota)[0].decode()
                self.assertIn('class="rolagem" tabindex="0" role="group" aria-label="', pagina)
                self.assertIn('<table aria-label="', pagina)
                self.assertIn('<th scope="col">', pagina)
                self.assertIn('.rolagem:focus-visible', pagina)
        html = servidor.campos_analise({'teste "a"': [{"a&b": "item"}]})
        self.assertIn('aria-label="Teste &quot;a&quot;"', html)
        self.assertIn('<th scope="col">A&amp;b</th>', html)
        dados = self.get("/transparencia/dados?q=SELECT+1+AS+total")[0].decode()
        self.assertIn("for='consulta-sql'", dados)
        self.assertIn('aria-label="Resultado da consulta SQL"', dados)
        self.assertIn('<th scope="col">total</th>', dados)
        self.assertIn('aria-label="Dicionário de despesa_evento"', dados)

    def test_cache_nao_recalcula(self):
        with patch.object(servidor, "painel", side_effect=AssertionError):
            for rota in (*prontos.PAINEIS, "ficha?id=L5", "painel?ano=2025"):
                for prefixo in ("/", "/api/"):
                    corpo, h = self.get(prefixo+rota)
                    self.assertEqual(h["X-Acervo"], "precalculado")
                    if prefixo == "/api/":
                        self.assertIn("publicacao", json.loads(corpo))

    def test_recortes_respeitam_filtros(self):
        for url in ("gastos?ano=2025", "gastos?subfuncao=12.306&ano=2025", "pagamentos?ano=2025"):
            _, h = self.get("/api/"+url)
            self.assertEqual(h["X-Acervo"], "precalculado")
        dados, h = self.get("/api/pagamentos?ano=2025&q=JADE")
        self.assertIsNone(h.get("X-Acervo"))
        self.assertEqual(json.loads(dados)["pago"], 120)
        dados, h = self.get("/api/gastos?ano=2025&subfuncao=12.306&fornecedor=22222222000122")
        self.assertIsNone(h.get("X-Acervo"))
        self.assertEqual(json.loads(dados)["pago"], 500)

    def test_cobertura_mensal_no_cache_e_ao_vivo(self):
        url = "/transparencia/api/pagamentos?ano=2025"
        cache, h = self.get(url)
        self.assertEqual(h["X-Acervo"], "precalculado")
        ao_vivo, h = self.get(url + "&limite=1")
        self.assertIsNone(h.get("X-Acervo"))
        cobertura = json.loads(cache)["cobertura_mensal"]
        self.assertEqual(cobertura, json.loads(ao_vivo)["cobertura_mensal"])
        self.assertEqual(cobertura["data_referencia"], HOJE.isoformat())
        self.assertIn("2025-01", cobertura["meses_com_registros"])
        h = self.get("/transparencia/pagamentos?ano=2025&q=inexistente")[0].decode()
        self.assertIn("nenhum corresponde aos filtros", h)
        self.assertIn("não comprova gasto zero", h)

    def test_pagamentos_cnpj_com_e_sem_pontuacao(self):
        url = "/transparencia/api/pagamentos?ano=2025&q="
        simples = json.loads(self.get(url + "22222222000122")[0])
        formatado = json.loads(self.get(url + "22.222.222%2F0001-22")[0])
        self.assertEqual(simples, formatado)
        self.assertEqual(simples["pago"], 120)
        self.assertTrue(simples["areas_arquivo_anual"])
        pagina = self.get("/transparencia/pagamentos?ano=2025&q=22222222000122")[0].decode()
        self.assertIn('href="?ano=2025&amp;q=22222222000122&amp;orgao=Prefeitura"', pagina)

    def test_ficha_so_vincula_documento_de_empresa(self):
        linhas = [dict(fornecedor="Empresa", fornecedor_documento="22.222.222/0001-22",
                       ano=2025, orgao="Prefeitura"),
                  dict(fornecedor="Pessoa", fornecedor_documento="***.123.456-**", ano=2025)]
        h = servidor.tabela_resumo(linhas, {"fornecedor": "Fornecedor"}, "Empenhos")
        self.assertEqual(h.count('href="/pagamentos'), 1)
        self.assertIn('/pagamentos?ano=2025&amp;q=22222222000122&amp;orgao=Prefeitura', h)

    def test_filtros_das_fichas_e_cobertura(self):
        h = self.get("/fichas?ano=2025&pagina=2&status=dentro")[0].decode()
        self.assertIn('value="dentro" selected', h)
        self.assertIn('href="?ano=2025&amp;status=acima"', h)
        h = self.get("/cobertura?ibge=3553807&ausentes=1&pagina=2")[0].decode()
        self.assertIn('name="ibge" value="3553807"', h)
        self.assertIn('name="ausentes" value="1" checked', h)
        self.assertIn('href="?ibge=3553807&amp;ausentes=1"', h)

    def test_fornecedor_concentracao_relatorio(self):
        r = self.api("fornecedores?id=22.222.222%2F0001-22")["dados"]
        self.assertEqual((r["pago"], r["participacao_pct"]), (120, 60))
        self.assertEqual(r["compras_com_item_homologado"], 1)
        r = self.api("concentracao?q=tce%20mensal&completo=1")["resultados"][0]
        self.assertEqual((r["total_pago"], r["top_5_pct"]), (150, 100))
        self.assertEqual(self.api("relatorios?id=2025-01")["dados"]["pago"], 200)
        self.assertEqual(self.api("orcamento?id=2025-6B")["dados"]["percentual_pago"], 50)

    def test_preco_por_unidade(self):
        r = self.api("precos?q=arroz&completo=1")
        self.assertEqual(r["total"], 2)
        self.assertEqual({v["unidade"]: v["mediana"] for v in r["resultados"]}, {"kg":5, "pacote":11})

    def test_catalogo_e_paginas(self):
        self.get("/analises")
        for tipo in analises.CATALOGO:
            self.get("/analises/"+tipo)
            d = self.api(tipo+"?limite=1")
            self.assertLessEqual(len(d["resultados"]), 1)
            if d["total"]:
                self.get("/analises/"+tipo+"?id="+d["resultados"][0]["id"])
        for url, status in (("contratos?id=falso", 404), ("xyz", 404), ("orcamento?ano=x", 400)):
            with self.assertRaises(urllib.error.HTTPError) as erro:
                self.api(url)
            self.assertEqual(erro.exception.code, status)

    def test_sem_imputar_contrato(self):
        d = self.api("contratos?id=C2")["dados"]
        self.assertIsNone(d["pago_confirmado"])
        self.assertEqual(d["pagamentos_candidatos"], [])
        self.assertEqual(d["compra"], "LE")

    def test_regiao_sem_imputar_zero(self):
        metricas = {"saude_hab": {"nome": "Saúde", "unidade": "R$"}}
        cidades = [dict(nome=n, indicadores={"saude_hab": v}) for n, v in
                   (("Taquarituba", 4), ("Fartura", None), ("Itaí", 6), ("Taguaí", 5))]
        dados = {"2025": dict(metricas=metricas, municipios=cidades)}
        resultado = []
        analises.indicadores({}, {}, dados, lambda *args, **d: resultado.extend(d["serie"]))
        r, = resultado
        self.assertEqual((r["media"], r["posicao_taquarituba"], r["municipios"]), (5, 3, 3))
        self.assertIsNone(r["Fartura"])

    def test_links_catalogo_respeitam_prefixo(self):
        for prefixo in ("", "/transparencia"):
            base = prefixo + "/api/pronto"
            catalogo = json.loads(self.get(base)[0])
            self.assertEqual(catalogo["pacote"], prefixo + "/dados/analises.zip")
            self.assertEqual(catalogo["banco"], prefixo + "/dados/analises.sqlite")
            for tipo, consulta in catalogo["consultas"].items():
                self.assertEqual(consulta["url"], base + "/" + tipo)
            url = catalogo["consultas"]["contratos"]["url"]
            for rota in (url, url + "?id=C2"):
                self.assertEqual(json.loads(self.get(rota)[0])["url"], url)

    def test_prefixo_nas_fontes_sem_alterar_texto_ou_url_externa(self):
        d = dict(url="/api/pronto/regiao", resultados=[
            dict(serie=[dict(fontes="/regiao?ano=2024"), dict(fontes="https://example.org/")]),
            dict(titulo="/compras?ano=2025", fontes="/compras?ano=2025")])
        servidor.prefixar_links_analise(d, "/transparencia")
        a, b = d["resultados"]
        self.assertEqual(a["serie"][0]["fontes"], "/transparencia/regiao?ano=2024")
        self.assertEqual(a["serie"][1]["fontes"], "https://example.org/")
        self.assertEqual(b["titulo"], "/compras?ano=2025")
        self.assertEqual(b["fontes"], "/transparencia/compras?ano=2025")

    def test_retomada_de_download_respeita_versao_do_arquivo(self):
        rota = "/transparencia/dados/analises.zip"
        dados, cabecalho = self.get(rota)
        tamanho = len(dados)
        for faixa, inicio, fim in (("bytes=0-19", 0, 19), ("bytes=20-", 20, tamanho-1),
                                   ("bytes=-30", tamanho-30, tamanho-1),
                                   (f"bytes=5-{tamanho+10}", 5, tamanho-1)):
            with self.subTest(faixa=faixa):
                pedido = urllib.request.Request(self.base + rota, headers={"Range": faixa})
                with urllib.request.urlopen(pedido, timeout=5) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.headers["Accept-Ranges"], "bytes")
                    self.assertEqual(r.headers["Content-Range"], f"bytes {inicio}-{fim}/{tamanho}")
                    self.assertEqual(int(r.headers["Content-Length"]), fim-inicio+1)
                    self.assertEqual(r.read(), dados[inicio:fim+1])
        self.assertTrue(cabecalho["ETag"])
        for versao, status in ((cabecalho["ETag"], 206), ('"anterior"', 200)):
            pedido = urllib.request.Request(self.base + rota, headers={"Range": "bytes=20-", "If-Range": versao})
            with urllib.request.urlopen(pedido, timeout=5) as r:
                self.assertEqual(r.status, status)
                self.assertEqual(r.read(), dados[20:] if status == 206 else dados)
        pedido = urllib.request.Request(self.base + rota, headers={"Range": f"bytes={tamanho}-"})
        with self.assertRaises(urllib.error.HTTPError) as erro:
            urllib.request.urlopen(pedido, timeout=5)
        with erro.exception as r:
            self.assertEqual(r.code, 416)
            self.assertEqual(r.headers["Content-Range"], f"bytes */{tamanho}")

    def test_head_disponivel_com_downloads_ocupados(self):
        rota = "/transparencia/dados/analises.zip"
        dados, cabecalho = self.get(rota)
        vagas = threading.BoundedSemaphore(2)
        with patch.object(servidor, "VAGAS_DOWNLOAD", vagas), vagas, vagas:
            pedido = urllib.request.Request(self.base + rota, method="HEAD")
            with urllib.request.urlopen(pedido, timeout=5) as resposta:
                self.assertEqual(resposta.status, 200)
                self.assertEqual(resposta.read(), b"")
                self.assertEqual(int(resposta.headers["Content-Length"]), len(dados))
                for campo in ("Content-Type", "Content-Disposition", "Cache-Control"):
                    self.assertEqual(resposta.headers[campo], cabecalho[campo])
            with self.assertRaises(urllib.error.HTTPError) as erro:
                self.get(rota)
            self.assertEqual(erro.exception.code, 503)
            self.assertGreater(int(erro.exception.headers["Retry-After"]), 0)
            erro.exception.close()
        self.assertEqual(self.get(rota)[0], dados)

    def test_downloads_conferem_com_dicionario_e_pagina(self):
        for prefixo in ("", "/transparencia"):
            dl = json.loads(self.get(prefixo + "/api/dados")[0])["download"]
            pagina = self.get(prefixo + "/dados")[0].decode()
            for campo, sufixo in (("sqlite", "sqlite"), ("sqlite_gz", "gz"),
                                  ("analises_sqlite", "analises"), ("analises_zip", "zip")):
                with self.subTest(prefixo=prefixo, campo=campo):
                    self.assertTrue(dl[campo].startswith(prefixo + "/dados/"))
                    self.assertIn(dl[campo], pagina)
                    dados = self.get(dl[campo])[0]
                    self.assertEqual(len(dados), dl["bytes_" + sufixo])
                    digest = hashlib.sha256(dados).hexdigest()
                    self.assertEqual(digest, dl["sha256_" + sufixo])
                    self.assertIn(digest, pagina)

    def test_dicionario_nao_mistura_publicacoes(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(consultas.abrir()) as con:
            raiz = Path(tmp)
            meta = json.loads((publico.pasta() / "meta.json").read_text(encoding="utf-8"))
            meta["execucao_id"] += 1
            with patch.object(publico, "pasta", return_value=raiz):
                for texto in ("{", json.dumps(meta)):
                    (raiz / "meta.json").write_text(texto, encoding="utf-8")
                    dl = consultas.dicionario(con)["download"]
                    self.assertIn("aviso", dl)
                    self.assertNotIn("sha256_sqlite", dl)
                meta["execucao_id"] -= 1
                (raiz / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
                (raiz / prontos.PACOTE).write_bytes(b"zip incompleto")
                dl = consultas.dicionario(con)["download"]
                self.assertIn("aviso", dl)
                self.assertNotIn("analises_zip", dl)
                self.assertNotIn("sha256_zip", dl)

    def test_pacote(self):
        dados, h = self.get("/dados/analises.zip")
        self.assertEqual(h.get_content_type(), "application/zip")
        with zipfile.ZipFile(io.BytesIO(dados)) as z:
            self.assertIsNone(z.testzip())
            for nome in z.namelist():
                self.assertNotIn(CPF.encode(), z.read(nome))
                if nome.endswith(".jsonl"):
                    meta = json.loads(z.read("catalogo.json"))
                    tipo = nome.split("/")[-1][:-6]
                    esperado = meta["paginas"][tipo] if "/" in nome else meta["consultas"][tipo]["registros"]
                    self.assertEqual(len(z.read(nome).splitlines()), esperado)
            self.assertEqual(json.loads(z.read("catalogo.json")), self.api(""))
            self.assertIn("paginas/ficha.jsonl", z.namelist())
            self.assertEqual(int(z.read("eventos.csv").splitlines()[-1].split(b";")[0]), self.api("")["ultimo_evento"])
        self.assertEqual(prontos.campo_csv("=1+1"), "'=1+1")
        self.get("/dados/analises.sqlite")

    def test_preserva_publicacao_em_falha(self):
        antes = self.api("")
        with patch.object(prontos, "pacote", side_effect=ValueError("falha simulada")):
            with self.assertRaisesRegex(ValueError, "simulada"):
                publico.gerar(hoje=HOJE, com_analises=True)
        self.assertEqual(self.api(""), antes)

    def test_falha_de_compressao_preserva_todos_os_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            raiz = Path(tmp)
            destino = raiz / publico.NOME_ARQUIVO
            nomes = (destino.name, destino.name + ".gz", prontos.BANCO, prontos.PACOTE, "meta.json")
            for nome in nomes:
                (raiz / nome).write_bytes(b"anterior")
            with patch.object(publico.shutil, "copyfileobj", side_effect=OSError("disco cheio")):
                with self.assertRaisesRegex(OSError, "disco cheio"):
                    publico.gerar(destino=destino, hoje=HOJE, com_analises=True)
            self.assertEqual(sorted(p.name for p in raiz.iterdir()), sorted(nomes))
            for nome in nomes:
                self.assertEqual((raiz / nome).read_bytes(), b"anterior")

    def test_interrupcao_na_troca_exige_republicacao(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(publico, "pasta", return_value=Path(tmp)):
            publico.gerar(hoje=HOJE, com_analises=True)
            self.assertTrue(publico.publicacao_atual(HOJE))
            substituir = publico.os.replace

            def interromper(origem, destino):
                if destino.name == "meta.json":
                    raise OSError("troca interrompida")
                substituir(origem, destino)

            with patch.object(publico.os, "replace", side_effect=interromper):
                with self.assertRaisesRegex(OSError, "troca interrompida"):
                    publico.gerar(hoje=HOJE, com_analises=True)
            self.assertFalse(publico.publicacao_atual(HOJE))
            publico.gerar(hoje=HOJE, com_analises=True)
            self.assertTrue(publico.publicacao_atual(HOJE))
            self.assertFalse(list(Path(tmp).glob("*.tmp")))
