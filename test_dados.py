"""Testes do arquivo anual do TCE-SP (tce_despesas_detalhe), do banco público (acervo/publico.py),
de /api/gastos, /api/sql e /dados, e dos ajustes de API (resumo truncado, números de processo).

Tudo em memória ou em pasta temporária: nada toca dados/ nem a rede.
"""
import datetime as dt
import gzip
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from acervo import banco, coletar, consultas, publico, resumos, servidor
from acervo.coletar import texto_busca
from acervo.fontes import ContasAnuais
from acervo.tce_detalhe import (COLUNAS, TCEDespesasDetalhe, codigo_subfuncao, filtrar_zip,
                                licitacao_no_historico)

CPF = "52998224725"
HOJE = dt.date(2026, 1, 15)


def _db(teste):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(banco.ESQUEMA)
    teste.addCleanup(con.close)
    return con


class Falsa:
    def __init__(self, itens, id):
        self.id, self.itens = id, itens

    def baixar(self, escopo):
        return b"{}"

    def limpar(self, escopo, bruto):
        return self.itens


def _rodar(con, fonte, itens, escopo="2025"):
    with mock.patch.object(coletar, "guardar_bruto", return_value={"arquivo": "x", "escopo": "x", "bytes": 0, "sha256": "x"}):
        return coletar.executar_fonte(con, Falsa(itens, fonte), [escopo])


# ---------------------------------------------------------------- arquivo anual do TCE

def _linha(id_, municipio="3553807", ano="2025", evento="Valor Pago", empenho="10-2025", valor="1.234,56",
           subfuncao="ALIMENTAÇÃO E NUTRIÇÃO", historico="Compra de alimentos", tipo_doc="CNPJ - PESSOA JURÍDICA",
           doc="46634218000107", nome="EMPRESA A"):
    campos = [id_, ano, "Taquarituba" if municipio == "3553807" else "Outra", municipio,
              "PREFEITURA MUNICIPAL DE TAQUARITUBA", "3", "Março", evento, empenho, tipo_doc, doc, nome,
              "10/03/2025", valor, "EDUCAÇÃO", subfuncao, "12", "ALIMENTACAO ESCOLAR", "2050", "Merenda", "TESOURO",
              "0220 - MERENDA", "PREGÃO PRESENCIAL", "33903007 - GÊNEROS DE ALIMENTAÇÃO", historico]
    return ";".join(campos)


def _zip(linhas, zip64=False):
    texto = (";".join(COLUNAS) + "\r\n" + "\r\n".join(linhas) + "\r\n").encode("latin-1")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        with z.open("despesas-2025.csv", "w", force_zip64=zip64) as f:
            f.write(texto)
    return buf.getvalue()


class TestArquivoAnualTCE(unittest.TestCase):
    def test_filtra_municipio_e_confere_crc(self):
        linhas = [_linha("1"), _linha("2", municipio="3500105"),
                  _linha("3", municipio="3500105", historico="cita 3553807 no texto"),   # código fora da coluna certa
                  _linha("4", evento="Empenhado")]
        for zip64 in (False, True):
            cab, sel, total = filtrar_zip(io.BytesIO(_zip(linhas, zip64)))
            self.assertEqual(cab.decode("latin-1").split(";"), COLUNAS)
            self.assertEqual([l.split(b";")[0] for l in sel], [b"1", b"4"])
            self.assertEqual(total, 4)

    def test_download_truncado_ou_corrompido_vira_erro(self):
        dados = _zip([_linha(str(i)) for i in range(300)])
        with self.assertRaises(ValueError):
            filtrar_zip(io.BytesIO(dados[:len(dados) // 2]))
        with self.assertRaises(ValueError):
            filtrar_zip(io.BytesIO(dados[:-30]))                 # sem o diretório central
        corrompido = bytearray(dados)
        corrompido[60] ^= 0xFF
        with self.assertRaises((ValueError, zlib.error)):
            filtrar_zip(io.BytesIO(bytes(corrompido)))
        with self.assertRaises(ValueError):
            filtrar_zip(io.BytesIO(b"nao e zip" * 10))

    def test_limpar_classifica_e_mascara(self):
        f = TCEDespesasDetalhe()
        bruto = (";".join(COLUNAS) + "\r\n" + "\r\n".join([
            _linha("1", historico="Licitacao de Registro de Precos: 000024/24 - Ano Mod.: 2024 - Modalidade: "
                                  "PREGAO ELETRONICO - No Mod.: 15 - resto"),
            _linha("2", subfuncao="SERVIÇOS URBNOS", tipo_doc="CPF - PESSOA FÍSICA", doc=CPF, nome=f"FULANO {CPF}",
                   historico="veiculo Spin Ano Fab. 2024 Ano Mod. 2025"),
            _linha("3", historico="PROCESSO ADM LICITATORIO No 12/2025. DOCUMENTOS NO FLOWDOCS"),
        ]) + "\r\n").encode("latin-1")
        itens = dict(f.limpar("2025", bruto))
        a, b, c = itens["1"], itens["2"], itens["3"]
        self.assertEqual(a["subfuncao_codigo"], "12.306")
        self.assertEqual(a["valor"], 1234.56)
        self.assertEqual(a["elemento_codigo"], "33903007")
        self.assertEqual(a["licitacao"]["ano"], 2024)
        self.assertEqual(a["licitacao"]["numero"], 15)
        self.assertEqual(a["licitacao"]["processo"], 24)
        self.assertEqual(a["licitacao"]["modalidade"], "PREGAO ELETRONICO")
        self.assertEqual(b["subfuncao_codigo"], "12.452")                 # grafia errada do TCE reconhecida
        self.assertIsNone(b["licitacao"])                                   # "Ano Mod." de veículo não é licitação
        self.assertEqual(b["fornecedor_documento"], "***.982.247-**")
        self.assertEqual(c["licitacao"]["tipo"], "processo administrativo")
        self.assertEqual((c["licitacao"]["processo"], c["licitacao"]["ano_processo"]), (12, 2025))

    def test_colunas_ou_municipio_errado_derrubam_a_coleta(self):
        f = TCEDespesasDetalhe()
        with self.assertRaises(ValueError):
            f.limpar("2025", b"a;b;c\r\n1;2;3\r\n")
        with self.assertRaises(ValueError):
            f.limpar("2025", (";".join(COLUNAS) + "\r\n" + _linha("1", municipio="3500105")).encode("latin-1"))
        with self.assertRaises(ValueError):
            f.limpar("2025", (";".join(COLUNAS) + "\r\n" + _linha("1") + ";extra").encode("latin-1"))

    def test_anos_pedidos(self):
        f = TCEDespesasDetalhe()
        with mock.patch.object(f, "publicado", return_value=False):
            self.assertEqual(f.escopos_padrao(dt.date(2026, 12, 16)), ["2025"])
            self.assertEqual(f.escopos_padrao(dt.date(2026, 12, 16), 2021), ["2024", "2025"])   # 175 MB por ano
        with mock.patch.object(f, "publicado", return_value=True):
            self.assertEqual(f.escopos_padrao(dt.date(2027, 3, 1)), ["2026", "2027"])

    def test_atas_do_ano_anterior_na_rotina(self):
        from acervo.novas_fontes import PNCPAtas
        self.assertEqual(PNCPAtas().escopos_padrao(dt.date(2026, 12, 17)), ["2025", "2026"])
        self.assertEqual(PNCPAtas().escopos_padrao(dt.date(2027, 1, 5)), ["2026", "2027"])

    def test_codigos_e_historico(self):
        self.assertEqual(codigo_subfuncao("ASSISTÊNCIA À CRIANÇA E AO ADOSLESCENTE"), "243")
        self.assertEqual(codigo_subfuncao("Assistência à Pessoa Idosa"), "241")
        self.assertIsNone(codigo_subfuncao("SUBFUNÇÃO INVENTADA"))       # nunca adivinha
        self.assertIsNone(licitacao_no_historico(None))


# ---------------------------------------------------------------- ajustes de API e coleta

class TestAjustesDeAPI(unittest.TestCase):
    def test_numeros_de_processo_normalizados(self):
        b = texto_busca({"t": "Pregão Nº 083/2021, processo 1.234/21, data 12/03/2021, CNPJ 46.634.218/0001-07"})
        self.assertIn("#83/2021#", b)
        self.assertIn("#1234/2021#", b)
        self.assertNotIn("#3/2021#", b)                  # data não vira número de processo
        self.assertNotIn("/2001#", b)                    # CNPJ também não
        con = _db(self)
        _rodar(con, "prefeitura_diario", [("m1", {"data": "2021-04-01", "titulo": "Extrato", "texto": "PREGÃO Nº 083/2021"}),
                                          ("m2", {"data": "2021-04-02", "titulo": "Outro", "texto": "PREGÃO Nº 183/2021"})])
        for q in ("83/2021", "083/2021", "83/21"):
            total, *_ = servidor.buscar_registros(con, {"q": q, "fonte": "prefeitura_diario"}, 50)
            self.assertEqual(total, 1, q)

    def test_resumo_avisa_quando_corta(self):
        con = _db(self)
        _rodar(con, "pncp_contratos", [(f"c{i}", {"data": "2025-01-01", "valor": 1.0, "pessoa": f"F{i}"}) for i in range(12)])
        r = servidor.resumo(con, {"fonte": "pncp_contratos", "limite": "5"})
        self.assertEqual((r["total_grupos"], r["truncado"], len(r["grupos"])), (12, True, 5))
        r = servidor.resumo(con, {"fonte": "pncp_contratos", "limite": "9999"})
        self.assertFalse(r["truncado"])
        self.assertIn("acima do máximo", r["aviso_limite"])

    def test_detalhe_do_tce_nao_soma_etapas(self):
        self.assertIsNotNone(servidor.motivo_sem_soma({"fonte": "tce_despesas_detalhe"}))
        self.assertIsNone(servidor.motivo_sem_soma({"fonte": "tce_despesas_detalhe", "evento": "Valor Pago"}))

    def test_dca_guarda_todas_as_linhas_do_anexo_ie(self):
        def linha(conta, valor, coluna="Despesas Pagas", anexo="DCA-Anexo I-E"):
            return {"exercicio": 2025, "cod_ibge": "3553807", "anexo": anexo, "coluna": coluna, "cod_conta": "TotalDespesas",
                    "conta": conta, "valor": valor, "instituicao": "Prefeitura"}
        itens = [linha("TotalDespesas", 10), linha("12 - Educação", 5), linha("10 - Saúde", 3), linha("09 - Previdência", 1), linha("02 - Judiciária", 1),
                 linha("10.301 - Atenção Básica", 2), linha("FU12 - Demais Subfunções", 1), linha("04.122 - Adm", 1),
                 linha("Despesas Exceto Intraorçamentárias", 9), linha("Despesas Intraorçamentárias", 1)]
        itens[0]["anexo"] = "DCA-Anexo I-D"
        itens[0]["cod_conta"] = "TotalDespesas"
        extra = [{"exercicio": 2025, "cod_ibge": "3553807", "anexo": "DCA-Anexo I-C", "coluna": "Receitas Brutas Realizadas",
                  "cod_conta": c, "conta": c, "valor": 1, "instituicao": "P"} for c in ("TotalReceitas", "RO1.7.1.0.00.0.0")]
        extra.append({"exercicio": 2025, "cod_ibge": "3553807", "anexo": "DCA-Anexo I-D", "coluna": "Despesas Pagas",
                      "cod_conta": "DO3.1.00.00.00.00", "conta": "Pessoal", "valor": 1, "instituicao": "P"})
        bruto = json.dumps({"hasMore": False, "count": len(itens + extra), "items": itens + extra}).encode()
        chaves = {k.split("-", 1)[1] for k, _ in ContasAnuais().limpar("2025", bruto)}
        self.assertTrue({"educacao", "saude", "saude_301", "previdencia", "funcao_12_demais_subfuncoes",
                         "subfuncao_04_122", "funcao_02", "despesas_exceto_intra", "despesas_intra"} <= chaves)


# ---------------------------------------------------------------- banco público

def _desp(id_, evento, empenho, valor, data, historico="", subf=("12", "12.306", "ALIMENTAÇÃO E NUTRIÇÃO"),
          elemento="33903007", forn="STAR", doc="11.111.111/0001-11", tipo="PJ", modalidade="PREGÃO PRESENCIAL"):
    return (id_, {"data": data, "valor": valor, "orgao": "PREFEITURA MUNICIPAL DE TAQUARITUBA", "pessoa": forn,
                  "titulo": f"{evento} {empenho}", "id_tce": id_, "ano": 2025, "mes": int(data[5:7]), "evento": evento,
                  "empenho": empenho, "fornecedor_tipo": tipo, "fornecedor_documento": doc,
                  "funcao_codigo": subf[0], "funcao": "EDUCAÇÃO", "subfuncao_codigo": subf[1], "subfuncao": subf[2],
                  "programa_codigo": "12", "programa": "P", "acao_codigo": "2050", "acao": "Merenda",
                  "fonte_recurso": "TESOURO", "codigo_aplicacao": "0220", "aplicacao": "MERENDA",
                  "modalidade_licitacao": modalidade, "elemento_codigo": elemento, "elemento": "E",
                  "historico": historico, "licitacao": licitacao_no_historico(historico)})


def _cenario(con):
    h83 = "Licitacao: 000083/21 - Ano Mod.: 2021 - Modalidade: PREGAO PRESENCIAL - No Mod.: 83"
    h5 = "Licitacao de Registro de Precos: 000009/24 - Ano Mod.: 2024 - Modalidade: PREGAO ELETRONICO - No Mod.: 5"
    _rodar(con, "tce_despesas_detalhe", [
        _desp("1", "Empenhado", "1-2025", 1000.0, "2025-02-01", h83),
        _desp("2", "Valor Liquidado", "1-2025", 1000.0, "2025-05-01", h83),
        _desp("3", "Valor Pago", "1-2025", 1000.0, "2025-05-10", h83),
        _desp("4", "Empenhado", "2-2025", 500.0, "2025-11-03", h5, forn="JADE", doc="22.222.222/0001-22"),
        _desp("5", "Valor Pago", "2-2025", 500.0, "2025-11-20", h5, forn="JADE", doc="22.222.222/0001-22"),
        _desp("6", "Valor Pago", "3-2025", 300.0, "2025-03-05", subf=("09", "09.272", "PREVIDÊNCIA"), elemento="31911308",
              forn="CAPS", doc="33.333.333/0001-33"),
        _desp("7", "Valor Pago", "4-2025", 60000.0, "2025-06-01", subf=("12", "12.361", "ENSINO FUNDAMENTAL"),
              elemento="33903900", forn="SEM CONTRATO LTDA", doc="44.444.444/0001-44", modalidade="DISPENSA DE LICITAÇÃO"),
        _desp("8", "Valor Pago", "5-2025", 70000.0, "2025-06-01", subf=("12", "12.361", "ENSINO FUNDAMENTAL"),
              elemento="33903900", forn="COM CONTRATO LTDA", doc="55.555.555/0001-55", modalidade="DISPENSA DE LICITAÇÃO"),
        _desp("9", "Valor Pago", "6-2025", 10.0, "2025-06-01", forn=f"FULANO {CPF}", doc="***.982.247-**", tipo="PF"),
    ])
    base = "https://pncp.gov.br/app/editais/46634218000107"
    _rodar(con, "pncp_licitacoes", [
        ("L5", {"data": "2024-03-01", "modalidade": "Pregão - Eletrônico", "numero": "005", "ano": 2024, "processo": "009/2024",
                "objeto": "Registro de preço de alimentos", "situacao": "Divulgada no PNCP", "srp_registro_de_precos": True,
                "valor_estimado": 900.0, "valor_homologado": 800.0, "controle_pncp": "L5", "link": f"{base}/2024/5"}),
        ("L37", {"data": "2025-04-01", "modalidade": "Pregão - Eletrônico", "numero": "037", "ano": 2025, "processo": "50/2025",
                 "objeto": "Compra parada", "situacao": "Divulgada no PNCP", "valor_estimado": 100.0, "valor_homologado": None,
                 "encerramento_propostas": "2025-06-01T09:00:00", "controle_pncp": "L37", "link": f"{base}/2025/37"}),
        ("LE", {"data": "2025-03-01", "modalidade": "Dispensa", "numero": "9", "ano": 2025, "processo": "60/2025",
                "objeto": "Contratação emergencial de coleta de lixo", "situacao": "Divulgada no PNCP",
                "controle_pncp": "LE", "link": f"{base}/2025/9"}),
    ])
    _rodar(con, "pncp_itens", [
        ("37-1", {"ano_compra": 2025, "sequencial_compra": 37, "numero_item": 1, "situacao_item": "Em andamento",
                  "tem_resultado": False, "valor_total_estimado": 50.0}),
        ("37-2", {"ano_compra": 2025, "sequencial_compra": 37, "numero_item": 2, "situacao_item": "Em andamento",
                  "tem_resultado": False, "valor_total_estimado": 50.0}),
        ("5-1", {"ano_compra": 2024, "sequencial_compra": 5, "numero_item": 1, "situacao_item": "Homologado",
                 "tem_resultado": True, "pessoa": "JADE", "valor_total_homologado": 800.0}),
    ])
    _rodar(con, "pncp_atas", [("A5", {"numero_ata": "1", "ano_ata": 2024, "controle_pncp": "A5", "controle_compra": "L5",
                                      "vigencia_inicio": "2024-04-10", "vigencia_fim": "2025-04-10", "cancelado": False})])
    _rodar(con, "pncp_contratos", [
        ("C1", {"controle_pncp": "C1", "pessoa": "LIXO SA", "fornecedor_documento": "66.666.666/0001-66",
                "data": "2023-02-01", "vigencia_inicio": "2023-02-01", "vigencia_fim": "2025-02-01"}),
        ("C2", {"controle_pncp": "C2", "controle_compra": "LE", "pessoa": "LIXO SA", "fornecedor_documento": "66.666.666/0001-66",
                "data": "2025-03-01", "vigencia_inicio": "2025-03-01", "vigencia_fim": "2025-09-01"}),
        ("C3", {"controle_pncp": "C3", "pessoa": "COM CONTRATO LTDA", "fornecedor_documento": "55.555.555/0001-55",
                "data": "2025-01-01"}),
    ])
    dca = [("educacao", "12 - Educação", 61500.0), ("funcao_12_demais_subfuncoes", "FU12 - Demais Subfunções", 1500.0),
           ("subfuncao_12_361", "12.361 - Ensino Fundamental", 130000.0), ("funcao_09", "09 - Previdência Social", 0.0),
           ("cultura", "13 - Cultura", 100.0),
           ("despesas_exceto_intra", "Despesas Exceto Intraorçamentárias", 131510.0),
           ("despesas_intra", "Despesas Intraorçamentárias", 300.0)]
    _rodar(con, "tesouro_dca", [(f"2025-{k}", {"ano": 2025, "indicador": k, "conta": c, "anexo": "DCA-Anexo I-E",
                                               "coluna": "Despesas Pagas", "medida": v, "data": "2025-12-31"})
                                for k, c, v in dca])
    _rodar(con, "fnde_pnae", [("2025-pnae_total", {"ano": "2025", "indicador": "pnae_total", "medida": 400.0, "ordens": 5})])
    _rodar(con, "prefeitura_diario", [("m1", {"data": "2024-03-02", "texto": "Extrato do PREGÃO ELETRÔNICO Nº 005/2024",
                                              "modalidade_ref": "PREGÃO ELETRÔNICO Nº 005/2024"})])


class TestBancoPublico(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(banco.ESQUEMA)
        _cenario(con)
        cls.destino = Path(cls.tmp.name) / "publico" / publico.NOME_ARQUIVO
        cls.meta = publico.gerar(origem=con, destino=cls.destino, hoje=HOJE)
        con.close()
        cls.pub = sqlite3.connect(cls.destino)
        cls.pub.row_factory = sqlite3.Row

    @classmethod
    def tearDownClass(cls):
        cls.pub.close()
        cls.tmp.cleanup()

    def q(self, sql, *a):
        return self.pub.execute(sql, a).fetchall()

    def test_arquivos_e_meta(self):
        self.assertTrue(self.destino.exists())
        gz = self.destino.with_name(self.destino.name + ".gz")
        self.assertEqual(gzip.decompress(gz.read_bytes()), self.destino.read_bytes())
        self.assertFalse(self.destino.with_suffix(".tmp").exists())
        self.assertEqual(self.meta["linhas"]["despesa_evento"], 9)
        self.assertEqual(len(self.meta["sha256_sqlite"]), 64)

    def test_ficha_realiza_cruzamentos_sem_duplicar(self):
        d = resumos.detalhe(self.pub, "L5")
        self.assertEqual(d["resumo"]["alta"], 500)
        self.assertEqual(d["resumo"]["diferenca"], -300)
        self.assertEqual(d["pagamentos"][0]["certeza"], "alta")
        self.assertEqual(len(d["atas"]), 1)
        self.assertEqual(len(d["itens"]), 1)
        self.assertTrue(d["alertas"])
        self.assertIsNone(resumos.detalhe(self.pub, "L37")["resumo"]["pago"])
        self.assertIsNone(resumos.detalhe(self.pub, "inexistente"))

    def test_certeza_altera_comparacao(self):
        eventos = [dict(licitacao_id="L", ano=2025, orgao="P", empenho=i, evento="Valor Pago",
                        valor=v, data="2025-01-01") for i, v in enumerate((95, 10))]
        ligs = [dict(origem_id=f"2025|P|{i}", destino_id="L", certeza=k)
                for i, k in enumerate(("alta", "media"))]
        contratos = [dict(licitacao_id="L", controle_pncp=k) for k in ("C", "D")]
        termos = [dict(controle_contrato="C")] * 3
        r, = resumos.fichas({"L": {"valor_homologado": 100}}, eventos, ligs, contratos, [], termos, 0.01)
        self.assertEqual((r["pago"], r["alta"], r["media"]), (105, 95, 10))
        self.assertEqual((r["status"], r["status_alta"]), ("acima", "dentro"))
        self.assertEqual((r["contratos"], r["aditivos"]), (2, 3))

    def test_pagamentos_e_lacunas(self):
        con = _db(self)
        _rodar(con, "tce_despesas", [
            (str(i), dict(data=mes+"-02", evento=ev, pessoa=f"JOSÉ {CPF}", orgao="P", valor=v))
            for i, (mes, ev, v) in enumerate([
                ("2024-01", "Valor Pago", 1), ("2025-01", "Valor Pago", 1.1),
                ("2025-01", "Valor Pago", 0.2), ("2025-03", "Valor Pago", 50),
                ("2025-03", "Empenhado", 50)])])
        cobertura, pagamentos, controle = resumos.series(con)
        self.assertEqual(controle["2025-01", "P"], 130)
        self.assertNotIn(CPF, str(pagamentos))
        publico._criar(con)
        publico._inserir(con, "pagamento_mensal", pagamentos)
        publico._inserir(con, "cobertura", cobertura)
        d = resumos.listar(con, "pagamentos", {"ano":"2025", "q":"jose"}, 1, 1)
        self.assertEqual((d["total"], d["pago"], d["meses_comuns"]), (2, 51.3, ["01"]))
        self.assertEqual((d["comparavel"], d["anterior"], d["variacao_pct"]), (1.3, 1, 30))
        def cobertura_mensal(q):
            return resumos.listar(con, "pagamentos", {"ano": "2025", "q": q}, 1, 1,
                                  referencia="2025-04-15")["cobertura_mensal"]
        sem_filtro = cobertura_mensal("")
        self.assertEqual(sem_filtro["meses_com_registros"], ["2025-01", "2025-03"])
        self.assertEqual(sem_filtro["meses_sem_registros_no_acervo"], ["2025-02", "2025-04"])
        self.assertEqual(sem_filtro["meses_sem_resultado_para_filtros"], [])
        filtrada = cobertura_mensal("outra empresa")
        self.assertEqual(filtrada["meses_com_registros"], [])
        self.assertEqual(filtrada["meses_sem_registros_no_acervo"], ["2025-02", "2025-04"])
        self.assertEqual(filtrada["meses_sem_resultado_para_filtros"], ["2025-01", "2025-03"])
        con.execute("UPDATE pagamento_mensal SET centavos=0 WHERE mes='2025-03'")
        self.assertEqual(cobertura_mensal("jose")["meses_com_registros"], ["2025-01", "2025-03"])
        r = resumos.listar(con, "cobertura", {"fonte":"tce_despesas"}, 1, 10)["registros"][0]
        self.assertIn("2025-02", r["lacunas"])
        self.assertNotIn("2025-03", r["lacunas"])
        self.assertEqual(resumos.intervalo("2024-12", "2025-01"), ["2024-12", "2025-01"])

    def test_empenho_soma_etapas_separadas(self):
        e = self.q("SELECT * FROM empenho WHERE empenho='1-2025'")[0]
        self.assertEqual((e["empenhado"], e["liquidado"], e["pago"]), (1000.0, 1000.0, 1000.0))

    def test_ligacoes(self):
        lig = {r["origem_id"]: (r["destino_id"], r["certeza"]) for r in
               self.q("SELECT * FROM ligacao WHERE origem_tipo='empenho'")}
        self.assertEqual(lig["2025|PREFEITURA MUNICIPAL DE TAQUARITUBA|2-2025"], ("L5", "alta"))
        self.assertEqual(lig["2025|PREFEITURA MUNICIPAL DE TAQUARITUBA|1-2025"][0], "tce:2021|PREGAO|83")
        l83 = self.q("SELECT * FROM licitacao WHERE licitacao_id='tce:2021|PREGAO|83'")[0]
        self.assertEqual((l83["origem"], l83["pago"]), ("historico_tce", 1000.0))
        self.assertEqual(self.q("SELECT destino_id FROM ligacao WHERE origem_tipo='documento'")[0][0], "L5")
        ata = self.q("SELECT * FROM ata")[0]
        self.assertEqual((ata["licitacao_id"], ata["fornecedores_itens"]), ("L5", "JADE"))

    def test_conciliacao_sem_intraorcamentarias(self):
        c = {(r["tipo"], r["chave"]): r for r in self.q("SELECT * FROM conciliacao")}
        self.assertEqual(c[("tce_x_dca_funcao", "12")]["status"], "nao_bate")     # 61500 x 131510 de propósito
        self.assertEqual(c[("tce_x_dca_funcao", "09")]["valor_a"], 0.0)           # 300 intra não entra
        self.assertEqual(c[("tce_x_dca_funcao", "09")]["status"], "bate")
        self.assertEqual(c[("tce_x_dca_funcao", "13")]["status"], "nao_bate")
        self.assertEqual(c[("tce_x_dca_total", "intraorcamentarias")]["status"], "bate")
        self.assertEqual(c[("tce_x_dca_demais_subfuncoes", "12.demais")]["valor_a"], 1510.0)
        self.assertEqual(c[("pnae_x_alimentacao", "12.306")]["status"], "informativo")
        self.assertEqual(c[("pago_x_homologado", "L5")]["status"], "bate")

    def test_alertas(self):
        tipos = {}
        for r in self.q("SELECT * FROM alerta"):
            tipos.setdefault(r["tipo"], []).append(r)
            self.assertTrue(r["prova"] and r["nao_prova"] and r["regra"])
        self.assertEqual([a["referencia_id"] for a in tipos["licitacao_sem_resultado"]], ["L37"])
        self.assertEqual([a["referencia_id"] for a in tipos["empenho_depois_do_fim_da_ata"]], ["A5"])
        self.assertEqual(tipos["pagamento_licitacao_antiga"][0]["referencia_id"],
                         "2025|PREFEITURA MUNICIPAL DE TAQUARITUBA|1-2025")
        self.assertEqual([a["referencia_id"] for a in tipos["fornecedor_sem_contrato_publicado"]], ["44.444.444/0001-44"])
        self.assertEqual([a["referencia_id"] for a in tipos["emergencial_apos_contrato_vencido"]], ["C2"])

    def test_sem_cpf(self):
        for tabela in publico.TABELAS:
            for linha in self.q(f"SELECT * FROM {tabela}"):
                self.assertNotIn(CPF, json.dumps(list(linha), ensure_ascii=False), tabela)

    def test_gastos(self):
        with mock.patch.object(publico, "arquivo", return_value=self.destino), \
                mock.patch.object(publico, "pasta", return_value=self.destino.parent):
            con = consultas.abrir()
            try:
                g = consultas.gastos(con, {"ano": "2025", "subfuncao": "12.306"})
                self.assertEqual(g["pago"], 1510.0)
                self.assertEqual(g["empenhado_liquido"], 1500.0)
                self.assertEqual(g["repasse_federal"]["valor"], 400.0)
                self.assertEqual({x["grupo"] for x in g["por_licitacao"]["grupos"]}, {"tce:2021|PREGAO|83", "L5", None})
                self.assertTrue(any(c.get("tipo") == "tce_x_dca_demais_subfuncoes" for c in g["conferencia_dca"]))
                with self.assertRaises(ValueError):
                    consultas.gastos(con, {"subfuncao": "12;306"})
                self.assertEqual(consultas.gastos(con, {"fornecedor": "44444444000144"})["pago"], 60000.0)
            finally:
                con.close()

    def test_sql_so_leitura(self):
        with mock.patch.object(publico, "arquivo", return_value=self.destino):
            r = consultas.executar_sql("SELECT COUNT(*) FROM despesa_evento")
            self.assertEqual(r["linhas"], [[9]])
            for q in ("PRAGMA table_info(meta)", "DELETE FROM meta", "ATTACH 'x.db' AS y", "SELECT randomblob(1000)",
                      "SELECT 1; DROP TABLE meta", "CREATE TABLE x(a)", "", "x" * 6000):
                with self.assertRaises(ValueError, msg=q):
                    consultas.executar_sql(q)
            with mock.patch.object(consultas, "SQL_MAX_S", 0.2):
                with self.assertRaises(ValueError):
                    consultas.executar_sql("WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM r) SELECT MAX(i) FROM r")
            with mock.patch.object(consultas, "SQL_MAX_LINHAS", 3):
                self.assertTrue(consultas.executar_sql("SELECT * FROM despesa_evento")["truncado"])
            self.assertEqual(self.q("SELECT COUNT(*) FROM meta")[0][0], len(self.meta) - 4)    # nada foi apagado

    def test_sql_ocupado(self):
        with mock.patch.object(publico, "arquivo", return_value=self.destino):
            for _ in range(consultas.SQL_SIMULTANEAS):
                consultas._VAGAS_SQL.acquire()
            try:
                with self.assertRaises(consultas.Ocupado):
                    consultas.executar_sql("SELECT 1")
            finally:
                for _ in range(consultas.SQL_SIMULTANEAS):
                    consultas._VAGAS_SQL.release()


class TestSiteDados(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        pasta = Path(cls.tmp.name)
        cls.patches = [mock.patch.object(banco, "PASTA_DADOS", pasta),
                       mock.patch.object(banco, "ARQUIVO_BANCO", pasta / "acervo.db")]
        for p in cls.patches:
            p.start()
        con = banco.conectar()
        _cenario(con)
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
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_fluxo(self):
        arq = publico.arquivo()
        if arq.exists():
            arq.unlink()
        st, _, corpo = self.get("/api/gastos?subfuncao=12.306")
        self.assertEqual(st, 503)                                      # banco público ainda não gerado
        self.assertIn("ainda não", json.loads(corpo)["erro"])
        self.assertEqual(self.get("/dados/acervo-publico.sqlite.gz")[0], 503)
        publico.gerar(hoje=HOJE)
        for caminho in ("/fichas?q=alimentos", "/ficha?id=L5", "/pagamentos?ano=2025", "/cobertura?ibge=3553807"):
            for prefixo in ("", "/api"):
                status, _, corpo = self.get(prefixo + caminho)
                self.assertEqual(status, 200, caminho)
                self.assertNotIn(CPF.encode(), corpo)
        self.assertEqual(self.get("/api/ficha?id=ausente")[0], 404)
        self.assertEqual(self.get("/api/ficha")[0], 400)
        self.assertEqual(self.get("/api/pagamentos?ano=20")[0], 400)
        self.assertEqual(json.loads(self.get("/api/ficha?id=L5")[2])["resumo"]["pago"], 500)
        st, _, corpo = self.get("/api/gastos?ano=2025&subfuncao=12.306")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(corpo)["pago"], 1510.0)
        q = urllib.parse.quote("SELECT fornecedor, fornecedor_documento FROM despesa_evento")
        st, _, corpo = self.get(f"/api/sql?q={q}")
        self.assertEqual(st, 200)
        self.assertNotIn(CPF.encode(), corpo)
        self.assertEqual(self.get("/api/sql?q=" + urllib.parse.quote("DELETE FROM meta"))[0], 400)
        for c in ("/dados", f"/dados?q={q}", "/dados?q=DROP+TABLE+meta", "/api/dados", "/api/conciliacoes?ano=2025",
                  "/api/alertas?tipo=licitacao_sem_resultado", "/llms.txt", "/api"):
            st, h, corpo = self.get(c)
            self.assertEqual(st, 200, c)
            self.assertNotIn(CPF.encode(), corpo, c)
        self.assertIn(b"/api/gastos", self.get("/llms.txt")[2])
        st, h, corpo = self.get("/dados/acervo-publico.sqlite.gz")
        self.assertEqual(st, 200)
        self.assertEqual(gzip.decompress(corpo), arq.read_bytes())
        self.assertEqual(self.get("/dados/../acervo.db")[0], 404)


if __name__ == "__main__":
    unittest.main()
