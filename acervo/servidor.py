"""Site (acervo) e API JSON do acervo de transparência. Só biblioteca padrão do Python.

Uso: python3 -m acervo.servidor [--host 0.0.0.0] [--porta 8430]
"""
import argparse
import csv
import datetime as dt
import html
import io
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import banco
from .painel import painel
from .temas import temas
from .indicadores import indicadores
from .regiao import comparacao, FILTRO_REGIAO
from . import graficos
from .saude import saude, RUINS
from .compras import compras
from .coletar import numero_normalizado
from . import consultas, publico, resumos, prontos
from .fontes import FONTES, SOMENTE_HISTORICO, VIZINHOS, sem_acento
from .privacidade import mascarar_obj, mascarar_texto, termo_e_cpf

TITULO = "Acervo de Transparência · Taquarituba/SP"
REPO = "https://github.com/PSOL-Taquarituba/transparencia"
REPO_CURTO = "github.com/PSOL-Taquarituba/transparencia"
DESCRICAO = ("Dados públicos de Taquarituba/SP (IBGE 3553807) copiados de fontes oficiais por script, com histórico "
             "auditável: orçamento, compras, pessoal, saúde, educação, saneamento e comparação com cidades vizinhas. "
             "Tem API JSON aberta e um guia para agentes de IA em /llms.txt.")
# (página, API equivalente, nome, o que responde). Usado no início, no /llms.txt, no /api e no sitemap.
GUIA = [
    ("/painel", "/api/painel", "Cidade em números", "População, PIB, receitas e pagamentos mês a mês."),
    ("/temas", "/api/temas", "Por tema", "Saúde, educação, saneamento, pessoal e repasses federais nas contas anuais."),
    ("/servicos", "/api/servicos", "Serviços e gastos", "Matrículas, Ideb, consultas, servidores por cargo e saneamento ao lado do gasto."),
    ("/compras", "/api/compras", "Compras e contratos", "Licitações, contratos, atas e aditivos cruzados com os pagamentos, com alertas de conferência."),
    ("/regiao", "/api/regiao", "Comparar cidades", "Taquarituba ao lado de Itaí, Fartura e Taguaí no mesmo ano."),
    ("/busca", "/api/registros", "Buscar", "Qualquer registro por palavra, fornecedor, órgão, período ou valor."),
    ("/dados", "/api/dados", "Dados abertos e SQL", "Gasto por área, licitação e fornecedor, conciliações, alertas, consulta SQL e download do banco."),
    ("/atualizacoes", "/api/execucoes", "Atualizações", "O que cada coleta trouxe, mudou ou removeu, com a cadeia de hashes."),
    ("/sobre", "/api", "Sobre e API", "Como o acervo funciona, fontes, privacidade e exemplos da API."),
]
# Imagens servidas pelo próprio site. Origem e licença de cada uma em IMAGENS (mostradas em /sobre).
PASTA_ESTATICA = Path(__file__).resolve().parent / "estatico"
ESTATICOS = {"favicon.ico": "image/x-icon", "icone.png": "image/png", "bandeira.png": "image/png",
             "vista.jpg": "image/jpeg"}
IMAGENS = [
    ("Bandeira de Taquarituba", "domínio público, arquivo do Wikimedia Commons",
     "https://commons.wikimedia.org/wiki/File:BandeiraTaquarituba.jpg"),
    ("Vista de Taquarituba a partir do lado oeste, 2007", "foto de José Reynaldo da Fonseca, licença CC BY 2.5, "
     "recortada e reduzida", "https://commons.wikimedia.org/wiki/File:Taquarituba_vista_do_oeste.jpg"),
]

POR_PAGINA = 50
LIMITE_MAX = 500
PAGINA_MAX = 20000          # OFFSET máximo de 10 milhões de linhas: além disso a página não existe
BUSCA_MAX_CARACTERES = 200
BUSCA_MAX_TERMOS = 10
PEDIDOS_SIMULTANEOS = 8     # instância doméstica: acima disso o pedido espera e, se demorar, recebe 503
ESPERA_VAGA_S = 15
CONSULTA_MAX_S = 30         # consulta SQL mais longa que isso é interrompida (503)
AUDITORIA_CACHE_S = 600     # a verificação completa leva segundos: o resultado vale por 10 min

# Coleções em que somar o campo valor dá um número sem sentido, e por quê.
SOMA_NAO_ADITIVA = {
    "pncp_licitacoes": "o campo valor traz o homologado quando existe e o estimado quando não; "
                       "use valor_homologado em /api/compras",
    "pncp_itens": "o campo valor traz o homologado quando existe e o estimado quando não; "
                  "use valor_homologado_total em /api/compras",
}


def motivo_sem_soma(p, agrupar=None):
    """Por que a soma de valores destes filtros não pode ser apresentada como total, ou None.

    Em tce_despesas o mesmo gasto aparece como Empenhado, Valor Liquidado e Valor Pago (e Anulação):
    somar etapas conta o mesmo dinheiro duas ou três vezes."""
    fonte = p.get("fonte")
    if not fonte:
        return "sem fonte escolhida a soma misturaria coleções diferentes (pagamentos, contratos, receitas)"
    if fonte in ("tce_despesas", "tce_despesas_detalhe") and not p.get("evento") and agrupar != "evento":
        return (f"em {fonte} o mesmo gasto aparece como empenho, liquidação e pagamento: "
                "escolha um evento (evento=Valor Pago para o desembolso) ou agrupe por evento")
    return SOMA_NAO_ADITIVA.get(fonte)


def numero_param(nome, s):
    """Valor monetário da URL: 1000, 1000.5, 1000,50, 1.000 ou 1.000,50. Formato ambíguo é erro (400),
    nunca filtro ignorado: ignorar ampliaria a consulta sem o leitor perceber."""
    t = (s or "").strip().replace("R$", "").replace(" ", "")
    if re.fullmatch(r"-?\d+(\.\d{1,2})?", t):
        return float(t)
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d{1,2})?|-?\d+,\d{1,2}", t):
        return float(t.replace(".", "").replace(",", "."))
    raise ValueError(f"{nome} inválido: {s!r}. Use 1000, 1000.50 ou 1.000,50")


def data_param(nome, s, fim=False):
    """AAAA, AAAA-MM ou AAAA-MM-DD. Em 'ate', ano ou mês incompletos valem até o fim do período."""
    t = (s or "").strip()
    if m := re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", t):        # 31/05/2026, como o leitor digita
        t = f"{m[3]}-{m[2]}-{m[1]}"
    if not re.fullmatch(r"[12]\d{3}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?", t):
        raise ValueError(f"{nome} inválido: {s!r}. Use AAAA, AAAA-MM, AAAA-MM-DD ou DD/MM/AAAA")
    if len(t) == 10:
        try:
            dt.date.fromisoformat(t)
        except ValueError as erro:
            raise ValueError(f"{nome} inválido: a data {s!r} não existe no calendário") from erro
    return t + "-99" if fim and len(t) < 10 else t


def like(termo):
    """Termo para LIKE ... ESCAPE '\\': % e _ digitados pelo leitor são literais, não curingas."""
    return "%" + termo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def url_segura(v):
    """Só http(s) e caminhos do próprio site viram link; javascript:, data: e outros viram texto."""
    t = str(v or "").strip()
    if re.match(r"(?i)https?://[^\s]", t) or (t.startswith("/") and not t.startswith("//")):
        return t
    return None


# ---------------------------------------------------------------- consultas

_NUMERO_BUSCA = re.compile(r"(\d{1,3}(?:\.\d{3})+|\d{1,6})/(\d{4}|\d{2})")


def filtros_registros(p):
    """Monta o WHERE a partir dos parâmetros da URL. Devolve (sql, args)."""
    w, a = [FILTRO_REGIAO], list(VIZINHOS)
    if p.get("fonte"):
        w.append("r.fonte = ?"); a.append(p["fonte"])
    else:
        # Sem coleção escolhida, a busca é só de Taquarituba. As cidades vizinhas servem para comparação
        # e continuam acessíveis pedindo a coleção pelo nome (fonte=regiao, por exemplo).
        w.append("r.fonte NOT IN (" + ",".join("?" for _ in so_comparacao()) + ")"); a.extend(so_comparacao())
    rem = p.get("removidos", "0")
    if rem in ("0", "1"):
        w.append("r.removido = ?"); a.append(int(rem))
    elif rem != "todos":
        raise ValueError("Use removidos=0 para ativos, removidos=1 para removidos ou removidos=todos.")
    q = p.get("q", "")
    if len(q) > BUSCA_MAX_CARACTERES:
        raise ValueError(f"busca longa demais: até {BUSCA_MAX_CARACTERES} caracteres")
    termos = sem_acento(q).split()
    if len(termos) > BUSCA_MAX_TERMOS:
        raise ValueError(f"busca com termos demais: até {BUSCA_MAX_TERMOS} palavras")
    for t in [*termos, p.get("pessoa", ""), p.get("orgao", "")]:
        if termo_e_cpf(t):
            raise ValueError("busca por CPF completo não é permitida; o acervo mostra CPF só mascarado")
    for termo in termos:
        formatos = resumos.formatos_cnpj(termo)
        if formatos:
            w.append("(r.busca LIKE ? OR r.busca LIKE ?)")
            a.extend(like(doc) for doc in formatos)
            continue
        num = _NUMERO_BUSCA.fullmatch(termo)
        if num and numero_normalizado(num[1], num[2]):
            # 83/2021, 083/2021 e 83/21 são o mesmo número: as coletas guardam a forma #83/2021# na busca
            # Itens gravados antes da normalização não têm nenhuma marca #N/AAAA#: para eles vale o texto cru.
            w.append("(r.busca LIKE ? ESCAPE '\\' OR (r.busca NOT LIKE '%#%/%#%' AND r.busca LIKE ? ESCAPE '\\'))")
            a.extend([like(f"#{numero_normalizado(num[1], num[2])}#"), like(termo)])
        else:
            w.append("r.busca LIKE ? ESCAPE '\\'"); a.append(like(termo))
    for campo in ("orgao", "pessoa"):
        if p.get(campo):
            w.append(f"r.{campo} LIKE ? ESCAPE '\\'"); a.append(like(p[campo]))
    if p.get("ano"):
        if not re.fullmatch("[12][0-9]{3}", p["ano"]):
            raise ValueError("ano inválido: use AAAA")
        w.append("r.data BETWEEN ? AND ?")
        a.extend([p["ano"], p["ano"] + "-99"])
    desde = data_param("desde", p["desde"]) if p.get("desde") else None
    ate = data_param("ate", p["ate"], fim=True) if p.get("ate") else None
    if desde and ate and desde > ate:
        raise ValueError("A data inicial deve ser anterior ou igual à data final.")
    if desde:
        w.append("r.data >= ?"); a.append(desde)
    if ate:
        w.append("r.data <= ?"); a.append(ate)
    if p.get("cnpj"):
        cnpj = re.sub(r"[./\s-]", "", p["cnpj"])
        if not re.fullmatch(r"[0-9]{14}", cnpj):
            raise ValueError("Informe os 14 dígitos do CNPJ do fornecedor.")
        w.append("EXISTS (SELECT 1 FROM versoes doc WHERE doc.hash=r.hash AND "
                 "replace(replace(replace(replace(json_extract(doc.dados, '$.fornecedor_documento'), "
                 "'.', ''), '/', ''), '-', ''), ' ', '') = ?)")
        a.append(cnpj)
    if p.get("evento"):
        w.append("EXISTS (SELECT 1 FROM versoes v2 WHERE v2.hash=r.hash AND json_extract(v2.dados, '$.evento') = ?)")
        a.append(p["evento"])
    if p.get("escopo"):
        w.append("r.escopo = ?"); a.append(p["escopo"])
    minimo = numero_param("valor_min", p["valor_min"]) if p.get("valor_min") else None
    maximo = numero_param("valor_max", p["valor_max"]) if p.get("valor_max") else None
    if minimo is not None and maximo is not None and minimo > maximo:
        raise ValueError("O valor mínimo deve ser menor ou igual ao valor máximo.")
    if minimo is not None:
        a.append(minimo); w.append("r.valor >= ?")
    if maximo is not None:
        a.append(maximo); w.append("r.valor <= ?")
    return ("WHERE " + " AND ".join(w)) if w else "", a


ORDENS = {"data": "r.data ASC, r.id", "-data": "r.data DESC, r.id DESC", "valor": "r.valor ASC, r.id",
          "-valor": "r.valor DESC, r.id", "alterado": "r.alterado_em DESC, r.id DESC"}


def inteiro(v, padrao, minimo=1, maximo=None):
    try:
        n = max(minimo, int(v))
    except (TypeError, ValueError):
        n = padrao
    return min(n, maximo) if maximo else n


def buscar_registros(con, p, limite):
    """Devolve (total, soma, pagina, linhas, info_soma). soma é None quando somar não faz sentido
    (info_soma['aviso'] diz por quê); info_soma['valores_ausentes'] conta itens sem valor, que SUM ignora."""
    where, args = filtros_registros(p)
    pagina = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
    ordem = ORDENS.get(p.get("ordem", "-data"), ORDENS["-data"])
    total, soma, com_valor = con.execute(
        f"SELECT COUNT(*), SUM(r.valor), COUNT(r.valor) FROM registros r {where}", args).fetchone()
    linhas = con.execute(
        f"SELECT r.*, v.dados FROM registros r JOIN versoes v ON v.hash = r.hash {where} "
        f"ORDER BY {ordem} LIMIT ? OFFSET ?", [*args, limite, (pagina - 1) * limite]).fetchall()
    aviso = motivo_sem_soma(p)
    ausentes = total - com_valor
    info = {"aviso": aviso, "valores_ausentes": ausentes,
            "parcial": bool(ausentes) and com_valor > 0 and not aviso}
    return total, (None if aviso else soma), pagina, linhas, info


def relacionados(con, r):
    """Em tce_despesas a chave inclui data e valor (a origem não tem identificador do lançamento). Quando a
    origem corrige um deles, o item antigo é marcado como removido e entra um novo. Esta lista liga os
    registros do mesmo empenho, evento e mês, para a linhagem não se perder. Parcelas distintas do mesmo
    empenho também aparecem aqui: a lista mostra o vínculo, não afirma que houve correção."""
    if r["fonte"] == "tce_despesas_detalhe":
        d = json.loads(r["dados"])
        return [{"id": x["id"], "data": x["data"], "valor": x["valor"], "evento": x["evento"],
                 "removido_na_origem": bool(x["removido"])}
                for x in con.execute(
                    "SELECT r.id, r.data, r.valor, r.removido, json_extract(v.dados, '$.evento') AS evento "
                    "FROM registros r JOIN versoes v ON v.hash = r.hash WHERE r.fonte = ? AND r.escopo = ? "
                    "AND r.id != ? AND r.orgao IS ? AND json_extract(v.dados, '$.empenho') = ? ORDER BY r.data, r.id LIMIT 50",
                    (r["fonte"], r["escopo"], r["id"], r["orgao"], d.get("empenho")))]
    if r["fonte"] != "tce_despesas":
        return []
    partes = r["chave"].split("|")
    if len(partes) < 6:
        return []
    prefixo = "|".join(partes[:4]) + "|"
    return [{"id": x["id"], "data": x["data"], "valor": x["valor"], "removido_na_origem": bool(x["removido"])}
            for x in con.execute(
                "SELECT id, data, valor, removido FROM registros WHERE fonte=? AND escopo=? AND id != ? "
                "AND substr(chave, 1, ?) = ? ORDER BY id LIMIT 50",
                (r["fonte"], r["escopo"], r["id"], len(prefixo), prefixo))]


def citacao(r, base):
    """Texto pronto para citar um registro: o quê, quanto, de onde, quando foi coletado e qual versão."""
    d = json.loads(r["dados"])
    f = FONTES.get(r["fonte"])
    partes = [d.get("titulo") or "Registro"]
    if isinstance(d.get("valor"), (int, float)):
        partes.append(reais(d["valor"]))
    if d.get("data"):
        partes.append(f"data {d['data']}")
    partes.append(f"Fonte: {f.publicador if f else r['fonte']}" + (f" ({d['link']})" if url_segura(d.get("link")) else ""))
    partes.append(f"Copiado pelo Acervo de Transparência de Taquarituba em {r['alterado_em'][:10]}, "
                  f"{base}/registro/{r['id']}, versão {r['hash'][:16]}")
    return ". ".join(partes) + ". Confira no link de origem antes de publicar."


def registro_json(r, completo=True):
    d = {"id": r["id"], "fonte": r["fonte"], "chave": r["chave"], "escopo": r["escopo"],
         "removido_na_origem": bool(r["removido"]), "hash": r["hash"],
         "primeira_execucao": r["primeira_execucao"], "ultima_execucao": r["ultima_execucao"],
         "alterado_em": r["alterado_em"]}
    dados = json.loads(r["dados"])
    d["dados"] = dados if completo else {k: dados.get(k) for k in ("data", "valor", "orgao", "pessoa", "titulo", "link")}
    return d


def historico(con, rid):
    out = []
    for e in con.execute(
            "SELECT e.tipo, e.hash_antes, e.hash_depois, x.id AS execucao, x.inicio, v.dados FROM eventos e "
            "JOIN execucoes x ON x.id = e.execucao_id LEFT JOIN versoes v ON v.hash = e.hash_depois "
            "WHERE e.registro_id = ? ORDER BY e.id", (rid,)):
        out.append({"tipo": e["tipo"], "execucao": e["execucao"], "quando": e["inicio"],
                    "hash_antes": e["hash_antes"], "hash_depois": e["hash_depois"],
                    "dados": json.loads(e["dados"]) if e["dados"] else None})
    return out


def diferencas(antes, depois):
    chaves = sorted(set(antes) | set(depois))
    return [(k, antes.get(k), depois.get(k)) for k in chaves if antes.get(k) != depois.get(k)]


def info_fontes(con):
    est = {r["fonte"]: r for r in con.execute(
        f"SELECT fonte, COUNT(*) n, SUM(removido) rem, MIN(data) ini, MAX(data) fim FROM registros r WHERE {FILTRO_REGIAO} GROUP BY fonte", tuple(VIZINHOS))}
    ult = {r["fonte"]: r for r in con.execute(
        "SELECT fonte, MAX(id) id, MAX(inicio) quando FROM execucoes WHERE status != 'erro' GROUP BY fonte")}
    out = []
    for f in FONTES.values():
        e, u = est.get(f.id), ult.get(f.id)
        out.append({"id": f.id, "nome": f.nome, "descricao": f.descricao, "publicador": f.publicador,
                    "periodicidade_origem": f.periodicidade,
                    "itens": (e["n"] - (e["rem"] or 0)) if e else 0, "removidos_na_origem": (e["rem"] or 0) if e else 0,
                    "data_mais_antiga": e["ini"] if e else None, "data_mais_recente": e["fim"] if e else None,
                    "ultima_coleta": u["quando"] if u else None, "ultima_execucao": u["id"] if u else None})
    return out


CAMPO_OK = re.compile(r"^[a-z_]{2,40}$")


def resumo(con, p):
    agrupar = p.get("agrupar", "pessoa")
    if agrupar in ("orgao", "pessoa", "escopo"):
        expr = f"r.{agrupar}"
    elif agrupar == "mes":
        expr = "substr(r.data, 1, 7)"
    elif agrupar == "ano":
        expr = "substr(r.data, 1, 4)"
    elif CAMPO_OK.match(agrupar):
        expr = f"json_extract(v.dados, '$.{agrupar}')"
    else:
        raise ValueError("agrupar inválido")
    where, args = filtros_registros(p)
    limite = inteiro(p.get("limite"), 50, 1, LIMITE_MAX)
    aviso = motivo_sem_soma(p, agrupar)
    ordem = "grupo" if agrupar in ("mes", "ano") else ("itens DESC, grupo" if aviso else "total DESC")
    linhas = con.execute(
        f"SELECT {expr} AS grupo, COUNT(*) AS itens, ROUND(SUM(r.valor), 2) AS total, "
        f"COUNT(*) - COUNT(r.valor) AS itens_sem_valor FROM registros r "
        f"JOIN versoes v ON v.hash = r.hash {where} GROUP BY grupo ORDER BY {ordem} LIMIT ?", [*args, limite])
    grupos = [dict(r) for r in linhas]
    if aviso:
        for g in grupos:
            g["total"] = None
    total_grupos = con.execute(
        f"SELECT COUNT(*) FROM (SELECT {expr} AS grupo FROM registros r JOIN versoes v ON v.hash = r.hash "
        f"{where} GROUP BY grupo)", args).fetchone()[0]
    pedido = p.get("limite")
    return {"agrupar": agrupar, "filtros": {k: v for k, v in p.items() if k not in ("agrupar", "limite")},
            "aviso": aviso,
            "limite": limite, "limite_maximo": LIMITE_MAX, "total_grupos": total_grupos,
            "truncado": total_grupos > len(grupos),
            "aviso_limite": (f"limite pedido ({pedido}) acima do máximo; usado {LIMITE_MAX}"
                             if pedido and pedido.isdigit() and int(pedido) > LIMITE_MAX else None),
            "metodo": "total é a soma de valor no grupo; itens_sem_valor não entram nela (ausência não é zero). "
                      "total fica null quando somar misturaria coisas diferentes (veja aviso).",
            "grupos": grupos}


# ---------------------------------------------------------------- formatação

def esc(s):
    return html.escape("" if s is None else str(s))


def reais(v):
    if v is None:
        return ""
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("−R$ " if v < 0 else "R$ ") + s


def data_br(s):
    if not s:
        return ""
    try:
        if len(s) > 10:
            return dt.datetime.fromisoformat(s).strftime("%d/%m/%Y %H:%M")
        return dt.date.fromisoformat(s).strftime("%d/%m/%Y")
    except ValueError:
        return s


def qs(p, **muda):
    q = {k: v for k, v in {**p, **muda}.items() if v not in (None, "")}
    return "?" + urllib.parse.urlencode(q) if q else ""


CSS = """
*{box-sizing:border-box}
body{margin:0;background:#fff;color:#111;font:18px/1.6 Georgia,"Times New Roman",serif}
main,header,footer{max-width:1360px;margin:0 auto;padding:0 28px}
main>p,main>h1,main>ul,main>ol:not(.lista),main>details>p{max-width:82ch}
.par{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(460px,100%),1fr));gap:0 44px;align-items:start}
.par>*{min-width:0}
.grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(230px,100%),1fr));gap:0 36px}
@media(min-width:1100px){
.colunas{columns:2;column-gap:52px}
.colunas section{break-inside:avoid}
.colunas section:first-child h3,.colunas>h2:first-child,.colunas section:nth-child(2)>h2{margin-top:8px}
.colunas section:empty{display:none}
.colunas h2{break-after:avoid}
.colunas p,.colunas>div,.colunas ul,.colunas details{break-inside:avoid}
}
header{padding-top:28px;border-bottom:1px solid #ccc;padding-bottom:12px}
header a.marca{color:#111;text-decoration:none;font-size:1.35em;font-weight:bold}
header a.marca img{vertical-align:-5px;margin-right:12px;border:1px solid #ccc}
.capa{max-width:1080px;margin:32px auto}
.capa h1{font-size:clamp(1.55em,4vw,2.2em);line-height:1.15;margin:0 0 18px}
.capa form{display:flex;gap:8px}
.capa input{flex:1;min-width:0;padding:12px;border:1px solid #8796aa;font:16px Arial,sans-serif}
.capa button{background:#103e67;border:none;padding:0 20px}
#como-navegar{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,290px),1fr));gap:0 26px;margin:24px 0}
#como-navegar a{border-top:1px solid #cad5dd;padding:14px 0;font-weight:bold;text-decoration:none;color:#103e67}
#como-navegar a:hover{text-decoration:underline}
#como-navegar small{display:block;color:#48535e;font:15px/1.5 Arial,sans-serif}
.capa figure.vista img{max-height:185px}
figure.vista{margin:20px 0 8px}
figure.vista img{display:block;width:100%;height:auto;max-height:340px;object-fit:cover}
figure.vista figcaption{color:#444;font-size:.75em;font-family:Arial,Helvetica,sans-serif;margin-top:4px}
nav{margin-top:6px;font-family:Arial,Helvetica,sans-serif;font-size:.85em}
nav a{margin-right:18px;display:inline-block;padding:2px 0}
nav a[aria-current]{color:#111;font-weight:bold;text-decoration:none;border-bottom:2px solid #111}
a.pular{position:absolute;left:-9999px}
a.pular:focus{left:8px;top:8px;background:#fff;padding:6px 10px;border:1px solid #111}
p.trilha{margin:20px 0 -16px;color:#444;font-size:.8em;font-family:Arial,Helvetica,sans-serif}
p.indice{font-family:Arial,Helvetica,sans-serif;font-size:.85em;line-height:2}
p.indice a{margin-right:14px;white-space:nowrap}
h3{font-size:1.05em;margin:28px 0 4px}
ol.lista li.vazio a{color:#555}
details{margin:12px 0}
summary{cursor:pointer;font-family:Arial,Helvetica,sans-serif;font-size:.85em;color:#0b3d91}
a{color:#0b3d91}
h1{font-size:1.6em;margin:28px 0 8px;font-weight:normal}
h2{font-size:1.2em;margin:32px 0 8px;border-bottom:1px solid #ddd;padding-bottom:4px;font-weight:normal}
p.sub,.meta{color:#444;font-size:.85em;font-family:Arial,Helvetica,sans-serif}
ol.lista{list-style:none;padding:0;margin:16px 0}
ol.lista li{padding:12px 0;border-bottom:1px solid #e5e5e5}
ol.lista .linha1{font-family:Arial,Helvetica,sans-serif;font-size:.8em;color:#444}
ol.lista .valor{float:right;font-family:Arial,Helvetica,sans-serif;font-weight:bold;color:#111;font-size:1.05em}
.removido{text-decoration:line-through;color:#666}
form.filtros{font-family:Arial,Helvetica,sans-serif;font-size:.85em;background:#f6f6f6;padding:12px;margin:16px 0;border:1px solid #e0e0e0}
form.filtros input,form.filtros select{box-sizing:border-box;max-width:100%;font-size:1em;padding:4px 6px;margin:0 10px 6px 0;border:1px solid #999;background:#fff}
form.filtros label{display:inline-flex;flex-direction:column;max-width:100%;vertical-align:top}
form.filtros details{margin:6px 0 10px}
form.filtros input[name=q]{width:320px}
button{font-size:1em;padding:4px 14px;border:1px solid #111;background:#111;color:#fff;cursor:pointer}
dl{display:grid;grid-template-columns:220px 1fr;gap:6px 16px;margin:12px 0}
dt{color:#444;font-family:Arial,Helvetica,sans-serif;font-size:.85em;padding-top:3px}
dd{margin:0;word-break:break-word}
.rolagem{overflow-x:auto}.valores th{width:30%;text-align:left}.valores td{overflow-wrap:anywhere}
.rolagem:focus-visible{outline:3px solid #075c84;outline-offset:-3px}
.rolagem tbody th[scope=row]{border-bottom:1px solid #e5e5e5}
table{border-collapse:collapse;width:100%;font-family:Arial,Helvetica,sans-serif;font-size:.85em;margin:12px 0}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #e5e5e5;vertical-align:top}
th{border-bottom:2px solid #111}
td.n{text-align:right;white-space:nowrap}
code{font-size:.85em;background:#f3f3f3;padding:1px 4px;word-break:break-all}
pre{background:#f6f6f6;padding:12px;overflow-x:auto;font-size:.8em}
.pag{font-family:Arial,Helvetica,sans-serif;margin:16px 0}
.pag a,.pag span{margin-right:14px}
.ok{color:#1a6b1a}.erro{color:#a40000}.alerta,.parcial{color:#8a5a00}
footer{margin-top:48px;padding:16px 20px 40px;border-top:1px solid #ccc;color:#444;font-family:Arial,Helvetica,sans-serif;font-size:.8em}
@media(max-width:640px){
body{font-size:17px}
main,header,footer{padding-left:14px;padding-right:14px}
main{overflow-x:auto}
dl{grid-template-columns:1fr;gap:0}
dd{margin-bottom:8px}
form.filtros input[name=q]{width:100%}
ol.lista .valor{float:none;display:block}
}
"""


# Coleções da página inicial agrupadas por assunto. Fonte nova sem grupo cai em "Outras".
GRUPOS = [
    ("orcamento", "Orçamento e contas", ["tce_despesas", "tce_despesas_detalhe", "tce_receitas", "tesouro_dca", "tesouro_fiscal", "cgu_emendas", "transferegov", "tce_iegm"]),
    ("compras", "Compras e contratos", ["pncp_licitacoes", "pncp_contratos", "pncp_atas", "pncp_aditivos", "pncp_itens", "prefeitura_licitacoes", "tce_obras"]),
    ("atos", "Atos oficiais e Câmara", ["prefeitura_diario", "prefeitura_legislacao", "camara_proposicoes", "tse_eleicoes"]),
    ("pessoal", "Pessoal", ["prefeitura_cargos", "camara_cargos", "prefeitura_concursos"]),
    ("saude", "Saúde e proteção social", ["sus_atendimentos", "sus_cnes", "mds_protecao"]),
    ("educacao", "Educação", ["inep_escola", "fnde_pnae", "fnde_pnate"]),
    ("saneamento", "Saneamento", ["sinisa_agua", "sinisa_esgoto", "sinisa_residuos", "sinisa_drenagem", "ibge_esgoto", "ibge_domicilios"]),
    ("cidade", "População e economia", ["ibge_cidade", "ibge_demografia", "ibge_economia", "ibge_ipca"]),
    ("vizinhos", "Cidades vizinhas", ["regiao", "itai_diario", "itai_licitacoes"]),
]

def so_comparacao():
    """Coleções de outras cidades: ficam fora da busca geral e das listas sem coleção escolhida."""
    return next(ids for chave, _, ids in GRUPOS if chave == "vizinhos")


MENU = [("/", "Início"), ("/analises", "Análises")] + [(u, nome) for u, _, nome, _ in GUIA]


def pagina(titulo, corpo, cabeca="", secao=None, trilha=()):
    """secao: endereço do item do menu a destacar (padrão: o que tem o mesmo nome do título).
    trilha: [(endereço, texto)] do caminho até a página, mostrado acima do título."""
    secao = secao or next((u for u, nome in MENU if nome == titulo), None)
    atual = ' aria-current="page"'
    links = MENU
    if secao == "/":
        links = [("/", "Início"), ("/analises", "Análises"), ("/busca", "Busca avançada"), ("/dados", "Dados abertos"), ("/sobre", "Sobre")]
    menu = "".join(f'<a href="{u}"{atual if u == secao else ""}>{esc(nome)}</a>' for u, nome in links)
    migalhas = ""
    if trilha:
        migalhas = '<p class="trilha">' + " › ".join(f'<a href="{u}">{esc(t)}</a>' for u, t in trilha) + " ›</p>"
    return f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(titulo)} · {esc(TITULO)}</title>
<meta name="description" content="{esc(DESCRICAO)}">
<link rel="alternate" type="application/json" href="/api" title="Índice da API JSON">
<link rel="alternate" type="text/plain" href="/llms.txt" title="Guia para agentes de IA">
<link rel="sitemap" type="application/xml" href="/sitemap.xml">
<link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" href="/estatico/icone.png">
<link rel="apple-touch-icon" href="/estatico/icone.png">{cabeca}
<style>{CSS}{graficos.CSS}</style></head><body>
<a class="pular" href="#conteudo">Pular para o conteúdo</a>
<header><a class="marca" href="/"><img src="/estatico/bandeira.png" alt="Bandeira de Taquarituba" width="43" height="30">{esc(TITULO)}</a>
<nav aria-label="Seções">{menu}</nav></header>
<main id="conteudo">{migalhas}{corpo}</main>
<footer>Confira os dados na fonte oficial antes de citar. · <a href="/atualizacoes">Atualizações</a> ·
<a href="{REPO}">Código aberto</a></footer>
</body></html>"""


def form_filtros(p, fonte=None):
    sel = '<select name="fonte"><option value="">todas as fontes</option>' + "".join(
        f'<option value="{f.id}"{" selected" if p.get("fonte") == f.id else ""}>{esc(f.nome)}</option>'
        for f in FONTES.values() if f.id not in so_comparacao()) + "</select>" if not fonte else f'<input type="hidden" name="fonte" value="{esc(fonte)}">'
    ordem = "".join(f'<option value="{k}"{" selected" if p.get("ordem", "-data") == k else ""}>{n}</option>'
                    for k, n in (("-data", "mais recentes"), ("data", "mais antigos"),
                                 ("-valor", "maior valor"), ("valor", "menor valor"),
                                 ("alterado", "alterados por último")))
    if not fonte:
        sel = f"<label>Fonte{sel}</label>"
    def data_filtro(k, titulo):
        valor = data_param(k, p[k]) if p.get(k) else ""
        # O navegador descarta anos e meses parciais em campos do tipo date.
        tipo = "text" if valor and len(valor) < 10 else "date"
        return f'<label>{titulo}<input type="{tipo}" name="{k}" value="{esc(valor)}"></label>'
    status = "".join(f'<option value="{k}"{" selected" if p.get("removidos", "0") == k else ""}>{n}</option>'
                     for k, n in (("0", "ativos"), ("todos", "ativos e removidos"), ("1", "somente removidos")))
    campos = (("ano", "Ano"), ("orgao", "Órgão"), ("pessoa", "Fornecedor ou contratado"),
              ("cnpj", "CNPJ do fornecedor"), ("escopo", "Escopo da coleta"), ("evento", "Evento"))
    aberto = " open" if any(p.get(k) for k, _ in campos) else ""
    extras = "".join(f'<label>{titulo}<input name="{k}" value="{esc(p.get(k))}"></label>' for k, titulo in campos)
    return f"""<form class="filtros" method="get">
<label>Buscar<input name="q" value="{esc(p.get('q'))}" placeholder="Merenda, fornecedor ou CNPJ"></label>{sel}<br>
{data_filtro("desde", "De")} {data_filtro("ate", "Até")}
<label>Valor mínimo (R$)<input name="valor_min" size="12" value="{esc(p.get('valor_min'))}"></label>
<label>Valor máximo (R$)<input name="valor_max" size="12" value="{esc(p.get('valor_max'))}"></label>
<label>Ordenar por<select name="ordem">{ordem}</select></label>
<label>Registros<select name="removidos">{status}</select></label>
<details{aberto}><summary>Mais filtros</summary>{extras}</details>
<button>Filtrar</button></form>"""


def lista_html(con, p, fonte=None):
    total, soma, pag, linhas, info = buscar_registros(con, p, POR_PAGINA)
    itens = []
    for r in linhas:
        cls = ' class="removido"' if r["removido"] else ""
        nome_fonte = "" if fonte else f" · {esc(FONTES[r['fonte']].nome) if r['fonte'] in FONTES else esc(r['fonte'])}"
        itens.append(
            f'<li><span class="valor">{reais(r["valor"])}</span>'
            f'<div class="linha1">{data_br(r["data"])} · {esc(r["orgao"])}{nome_fonte}'
            f'{" · removido na origem" if r["removido"] else ""}</div>'
            f'<a href="/registro/{r["id"]}"{cls}>{esc(r["titulo"])}</a></li>')
    paginas = max(1, -(-total // POR_PAGINA))
    nav = '<div class="pag">'
    if pag > 1:
        nav += f'<a href="{qs(p, pagina=pag - 1)}">← anterior</a>'
    nav += f"<span>página {pag} de {paginas}</span>"
    if pag < paginas:
        nav += f'<a href="{qs(p, pagina=pag + 1)}">próxima →</a>'
    # O deslocamento da API depende do tamanho da página, inclusive no CSV.
    api = "/api/registros" + qs(p, pagina=pag, limite=POR_PAGINA, formato=None)
    csvq = "/api/registros" + qs(p, pagina=pag, limite=POR_PAGINA, formato="csv")
    nav += f'· <a href="{esc(api)}">ver esta página em JSON</a> · <a href="{esc(csvq)}">baixar CSV desta página</a></div>'
    mostra_soma = soma is not None and (p.get("fonte") == "tce_receitas" or p.get("evento") == "Valor Pago")
    resumo_txt = (f"<p class='sub'>{total:,} itens".replace(",", ".")
                  + (f" · soma dos valores: {reais(soma)}" if mostra_soma else "")
                  + (f" ({info['valores_ausentes']} sem valor na origem, fora da soma)"
                     if mostra_soma and info["valores_ausentes"] else "") + "</p>")
    return resumo_txt + (f'<ol class="lista">{"".join(itens)}</ol>' if itens else "<p>Nada encontrado.</p>") + nav


def html_comparacao(d):
    ano = d["ano"]
    cidades = d["municipios"]
    ref = d.get("referencias")
    links = " · ".join(f'<a href="?ano={a}">{a}</a>' if a != ano else f"<b>{a}</b>" for a in d["anos"])
    partes = [f'<h1>Taquarituba e região · {ano or "sem dados"}</h1><nav>{links}</nav>',
              f'<p class="sub">{esc(d["metodo"])}</p>',
              '<p>O traço indica falta de dados comparáveis. Cada barra usa o maior valor da própria linha.</p>']
    if ref:
        por_codigo = {c["municipio_ibge"]: c for c in cidades}
        cidades = [por_codigo[c] for c in ["3553807", *ref["selecionadas"]]]
        nomes = " e ".join(esc(c["nome"]) for c in cidades[1:])
        partes.insert(1, f'<h2>Referências de Taquarituba · {nomes}</h2>'
                      f'<p>Entre os três vizinhos do acervo, estes dois têm os perfis mais próximos '
                      f'pelos critérios abaixo. A seleção usa dados de {ref["ano"]} e do Censo de {ref["censo"]} '
                      'e permanece a mesma ao mudar o ano do painel.</p>')
        partes.insert(2, _criterios_regionais(ref))
    else:
        partes.append('<p>Sem base comum completa para selecionar referências. Exibindo toda a região.</p>')
    if d.get("notas_cobertura"):
        notas = ", ".join(f"{k}: {v}" for k, v in sorted(d["notas_cobertura"].items()) if v)
        if notas:
            partes.append(f'<p class="sub">Edições estruturais exibidas · {esc(notas)}</p>')
    meses = d["meses_sus_referencia"]
    if meses:
        partes.append('<p>Meses de processamento das consultas · ' + ", ".join(m[5:] for m in meses) + '</p>')
    else:
        partes.append('<p>Sem meses de referência de Taquarituba.</p>')
    partes.append(_tabela_regional(d, cidades))
    if ref:
        partes.append('<details><summary>Ver a região completa, com os três vizinhos</summary>'
                      + _tabela_regional(d, d["municipios"]) + '</details>')
    if meses:
        for c in d["municipios"]:
            if c["indicadores"]["consultas"] is None:
                partes.append(f'<p class="sub">{esc(c["nome"])} · registros de consultas em '
                              f'{len(set(meses) & set(c["meses_disponiveis"]))} de {len(meses)} meses. '
                              'A falta de lançamentos não comprova falta de atendimento.</p>')
    partes.append('<h2>Conferir na origem</h2>')
    for c in d["municipios"]:
        partes.append(f'<details><summary>{esc(c["nome"])}</summary>')
        for chave, rid in sorted(c["registros"].items()):
            v = c["valores_origem"][chave]
            partes.append(f'<div><a href="/registro/{rid}">{esc(chave)} · {esc(v)}</a></div>')
        partes.append('</details>')
    partes.append(f'<p><a href="/api/regiao?ano={ano}">Comparação em JSON</a></p>')
    return pagina("Comparar cidades", "".join(partes))


def inicio_tabela(titulo, colunas):
    """Título e nomes de colunas em texto puro. A área de rolagem aceita as setas do teclado."""
    cab = "".join(f'<th scope="col">{esc(c)}</th>' for c in colunas)
    return (f'<div class="rolagem" tabindex="0" role="group" aria-label="{esc(titulo)} · rolagem horizontal">'
            f'<table aria-label="{esc(titulo)}"><thead><tr>{cab}</tr></thead><tbody>')


def _criterios_regionais(ref):
    partes = ['<details><summary>Como foram escolhidas as referências?</summary>'
              '<p>Cada dimensão tem peso de um terço. Para população, valor das lavouras por habitante '
              'e pessoal ocupado por mil habitantes, dividimos a diferença absoluta pelo maior dos dois valores. '
              'Dois zeros indicam diferença zero. A dimensão econômica usa a média dos dois últimos indicadores.</p>'
              '<p>Infraestrutura usa a média das diferenças absolutas de cobertura de água, esgoto e coleta '
              'de lixo em pontos percentuais. A tabela mostra as diferenças em escala de 0 a 100. '
              'Quanto menor a distância, mais semelhantes são os perfis. A medida não avalia gestão municipal.</p>',
              inicio_tabela("Diferenças em relação a Taquarituba",
                            ["Município", "Porte", "Infraestrutura", "Economia", "Distância média"])]
    for linha in ref["distancias"]:
        valores = "".join('<td>' + f'{linha[k]*100:.2f}'.replace(".", ",") + '</td>'
                          for k in ("porte", "infraestrutura", "economia", "distancia"))
        partes.append(f'<tr><th scope="row">{esc(linha["nome"])}</th>{valores}</tr>')
    partes.append(f'</tbody></table></div><p><a href="?ano={ref["ano"]}">Conferir os dados de {ref["ano"]}</a>'
                  ' · IBGE, Censo, PAM e CEMPRE. A seleção usa o ano comum mais recente com dados completos.</p></details>')
    return "".join(partes)


def _tabela_regional(d, cidades):
    titulo = "Indicadores de " + ", ".join(c["nome"] for c in cidades)
    partes = [inicio_tabela(titulo, ["Indicador"] + [c["nome"] for c in cidades])]
    for k, meta in d["metricas"].items():
        valores = [c["indicadores"][k] for c in cidades]
        maior = max([v for v in valores if v is not None] + [0])
        partes.append(f'<tr><th scope="row">{esc(meta["nome"])} ({esc(meta["unidade"])})</th>')
        for i, valor in enumerate(valores):
            if valor is None:
                partes.append('<td>—</td>')
                continue
            texto = f"{valor:,}" if isinstance(valor, int) else f"{valor:,.2f}"
            texto = texto.translate(str.maketrans(",.", ".,"))
            cor = "#086859" if i == 0 else "#486691"
            largura = max(0, valor) / maior * 100 if maior else 0
            partes.append(f'<td>{texto}<div style="background:{cor};width:{largura:.2f}%;height:6px"></div></td>')
        partes.append('</tr>')
    partes.append('</tbody></table></div>')
    return "".join(partes)


def html_servicos(d):
    ano = d["ano"]
    anos = " · ".join(f'<a href="?ano={a}">{a}</a>' if a != ano else f"<b>{a}</b>" for a in d["anos"])
    partes = [f"""<h1>Serviços e gastos de Taquarituba</h1>
        <p>Compare os anos nas tabelas. Escolha o ano dos detalhes · {anos}</p>
        <nav><a href="#ensino">Ensino</a><a href="#sus">Consultas</a>
        <a href="#quadro">Servidores</a><a href="#rede">Esgoto</a></nav>
        <p class="sub">O traço indica dado indisponível. Os valores estão em reais de cada ano.</p>"""]

    def link(item, texto):
        return f'<a href="/registro/{item["registro"]}">{esc(texto)}</a>'

    def gasto(r, k):
        v = r["pagamentos"].get(k)
        return link(v, reais(v["medida"])) if v else None

    def tabela(titulo, colunas, linhas):
        partes.append(inicio_tabela(titulo, colunas))
        for linha in linhas:
            partes.append("<tr>")
            for i, v in enumerate(linha):
                texto = v if v is not None and v != "" else "—"
                partes.append(f'<th scope="row">{texto}</th>' if i == 0 else f'<td>{texto}</td>')
            partes.append("</tr>")
        partes.append("</tbody></table></div>")
        if aberto:
            aberto.pop()
            partes.append("</div>")

    def secao(id_, titulo, i):
        partes.append(f'<h2 id="{id_}">{titulo}</h2><p class="sub">{esc(d["metodo"][i])}</p>')

    serie = d["serie"]
    cres = sorted(serie, key=lambda r: r["ano"])
    anos_g = [r["ano"] for r in cres]

    def grafico(valores, legenda, **kw):
        # Abre o par gráfico + tabela. A tabela que vem logo depois fecha o par.
        partes.append('<div class="par">' + graficos.colunas(anos_g, [("Valor", valores)], legenda=legenda, tabela=False, **kw))
        aberto.append(True)

    aberto = []

    secao("ensino", "Quanto foi pago em educação infantil por matrícula?", 1)
    grafico([r["infantil_por_matricula"] for r in cres], "Pago em educação infantil por matrícula de creche e pré. Ano sem coluna é ano sem dado", dinheiro=True)
    tabela("Educação infantil por matrícula", ["Ano", "Creche e pré", "Pago em educação infantil", "Por matrícula"],
           ([r["ano"], r["matriculas_infantil"], gasto(r, "educacao_365"),
             reais(r["infantil_por_matricula"])] for r in serie))
    partes.append("<h3>Ensino fundamental e médio (rede pública)</h3>")
    tabela("Ensino fundamental e médio", ["Ano", "Matrículas 1º ao 5º", "Ideb iniciais", "Ideb finais", "Ideb médio", "PNAE (FNDE)", "PNATE (FNDE)", "Pago em todo o fundamental"],
           ([r["ano"], r["matriculas_1_a_5"], r["ideb_1_a_5"], r.get("ideb_finais"), r.get("ideb_medio"),
             link(r["pnae"], reais(r["pnae"]["medida"])) if r.get("pnae") else None,
             link(r["pnate"], reais(r["pnate"]["medida"])) if r.get("pnate") else None,
             gasto(r, "educacao_361")] for r in serie))
    if d["escola"]:
        partes.append(f'<details><summary>Detalhes da rede municipal em {ano}</summary>')
        for v in d["escola"].values():
            partes.append(f'<div>{esc(v["nome"])} · {link(v, v["medida"])}</div>')
        partes.append("</details>")

    secao("sus", "Consultas médicas em atenção primária", 2)
    grafico([r["procedimentos"].get("0301010064") if len(r["meses_sus"]) == 12 else None for r in cres],
            "Consultas registradas por ano. Só anos com os 12 meses; os demais ficam sem coluna", inteiro=True)
    tabela("Consultas de atenção primária", ["Ano", "Meses", "Consultas", "Pago em atenção básica", "Gasto por consulta registrada"],
           ([r["ano"], len(r["meses_sus"]) or None, r["procedimentos"].get("0301010064"),
             gasto(r, "saude_301"), reais(r["atencao_basica_por_consulta_primaria"])] for r in serie))
    if d["sus"]:
        partes.append(f"<h3>Produção ambulatorial em {ano}</h3>")
        codigos = sorted({k for mes in d["sus"].values() for k in mes})
        nomes = {k: v["nome"].capitalize() for mes in d["sus"].values() for k, v in mes.items()}
        tabela(f"Produção ambulatorial em {ano}", ["Mês"] + [nomes[k] for k in codigos],
               ([m] + [link(mes[k], mes[k]["quantidade"]) if k in mes else None for k in codigos]
                for m, mes in d["sus"].items()))

    secao("quadro", "Quantas pessoas trabalham na Prefeitura?", 0)
    grafico([(r["quadro"] or {}).get("servidores") for r in cres],
            "Servidores na folha de referência de cada ano (a mais recente coletada no ano)", inteiro=True)
    tabela("Servidores da Prefeitura", ["Folha", "Servidores", "Vínculos", "Pessoal e encargos no ano"],
           ([r["folha"] or r["ano"], (r["quadro"] or {}).get("servidores"),
             (r["quadro"] or {}).get("vinculos"), gasto(r, "pessoal")] for r in serie))
    for mes, folha in sorted(d["folhas"].items(), reverse=True):
        linhas = sorted(((k, v) for k, v in folha.items() if k != "total"),
                        key=lambda par: (-par[1]["servidores"], par[0]))
        if not linhas:
            continue
        partes.append(f'<details><summary>{mes} · ver {len(linhas)} cargos</summary>')
        topo = linhas[0][1]["servidores"]
        tabela("Pessoas e vínculos por cargo", ["Cargo", "Pessoas", "Vínculos"],
               ([link(v, cargo), f'<meter min="0" max="{topo}" value="{v["servidores"]}"></meter> '
                  f'{v["servidores"]}', v["vinculos"]] for cargo, v in linhas))
        partes.append("</details>")

    secao("rede", "Água, esgoto e resíduos sólidos", 3)
    partes.append("<p>O percentual tratado considera só o esgoto coletado. Uma economia ativa "
                  "é uma unidade atendida, como uma residência ou loja.</p>")
    for r in serie:
        blocos = [("Esgoto (SINISA)", r.get("sinisa")), ("Água (SINISA)", r.get("sinisa_agua")),
                  ("Resíduos sólidos (SINISA)", r.get("sinisa_residuos")),
                  ("Drenagem e águas pluviais (SINISA)", r.get("sinisa_drenagem"))]
        if any(b for _, b in blocos):
            for nome_bloco, dados_b in blocos:
                if not dados_b:
                    continue
                prestador = next(iter(dados_b.values())).get("prestador")
                sub = f" · {esc(prestador)}" if prestador else ""
                partes.append(f'<h3>{r["ano"]} · {nome_bloco}{sub}</h3>')
                for v in dados_b.values():
                    unidade = "%" if v["unidade"] == "Percentual" else " " + v["unidade"]
                    valor = str(v["medida"]).replace(".", ",") + unidade
                    partes.append(f'<p>{esc(v["nome"])} · {link(v, valor)}</p>')
            municipal = gasto(r, "saneamento") or "sem registro específico"
            partes.append(f'<p>Pagamento municipal na função saneamento · {municipal}</p>')
    if d.get("domicilios"):
        dom = d["domicilios"]
        partes.append(f'<h3>Censo {esc(dom["ano"])} · Água e destino do lixo (domicílios)</h3>')
        for k in ("agua_72129", "agua_72144", "agua_72153", "lixo_10972", "lixo_2520", "lixo_72122"):
            v = dom["dados"].get(k)
            if v:
                partes.append(f'<p>{esc(v["nome"])} · {link(v, v["medida"])}</p>')
    if not any(r["sinisa"] or r.get("sinisa_agua") or r.get("sinisa_residuos") or r.get("sinisa_drenagem") for r in serie):
        partes.append("<p>Sem dados do SINISA no acervo.</p>")

    if d.get("iegm"):
        partes.append('<h2 id="iegm">Avaliação de gestão · IEG-M (TCE-SP)</h2>')
        tabela("Avaliação de gestão municipal", ["Dimensão", "Conceito"],
               ([link(v, v["conta"]), f'<b>{esc(v["conceito"])}</b>'] for v in d["iegm"].values()))

    if d.get("protecao_social"):
        ps = d["protecao_social"]
        partes.append(f'<h2 id="social">Proteção social (CadÚnico, Bolsa Família, BPC) · {esc(ps.get("competencia") or "")}</h2>')
        if ps.get("indicadores"):
            tabela("Proteção social", ["Indicador", "Valor"],
                   ([link(v, v["conta"]), f'{v["medida"]} {v["unidade"]}'] for v in ps["indicadores"].values()))
        if ps.get("equipamentos"):
            partes.append(f'<p>Unidades e ações no SUAS ({ps["total_equipamentos"]}): '
                          + ", ".join(esc(e["nome"]) for e in ps["equipamentos"][:8]) + "</p>")

    if d.get("camara") or d.get("concursos"):
        partes.append('<h2 id="camara">Câmara Municipal e Concursos Públicos</h2>')
        cam = d.get("camara")
        if cam:
            if cam.get("quadro_atual"):
                q = cam["quadro_atual"]
                partes.append(f'<p>Folha da Câmara ({esc(cam["ultima_folha"])}): <b>{q["servidores"]}</b> servidores ativos ({q["vinculos"]} vínculos).</p>')
            if cam.get("vereadores"):
                partes.append(f'<p>Vereadores na legislatura: {len(cam["vereadores"])}.</p>')
            if cam.get("por_ano_tipo"):
                tabela("Atos da Câmara Municipal", ["Ano · Tipo de proposição/ato", "Quantidade"],
                       ([k, v] for k, v in list(cam["por_ano_tipo"].items())[:20]))
        conc = d.get("concursos")
        if conc:
            partes.append(f'<p>Concursos e processos seletivos publicados: <b>{conc["total"]}</b> edições registradas.</p>')

    if d.get("demografia") or d.get("economia"):
        partes.append('<h2 id="economia">Demografia (Censo 2022) e Economia/Agro (IBGE)</h2>')
        if d.get("demografia"):
            dem = d["demografia"]
            chaves_dom = [k for k in sorted(dem["dados"]) if k.startswith(("urbano_rural_", "alfabetizacao_", "cor_raca_"))]
            if chaves_dom:
                tabela("Demografia do Censo 2022", ["Censo 2022", "Valor"],
                       ([link(dem["dados"][k], dem["dados"][k]["nome"]),
                         f'{dem["dados"][k]["medida"]} {dem["dados"][k]["unidade"]}'] for k in chaves_dom[:15]))
        if d.get("economia") and d["economia"].get("cempre"):
            tabela("Empresas e emprego", ["CEMPRE · Empresas e emprego", "Último ano", "Valor"],
                   ([link(v, v["nome"]), v["ano"], f'{v["medida"]} {v["unidade"]}'] for v in d["economia"]["cempre"].values()))

    partes.append(f'<p><a href="/api/servicos?ano={ano}">Dados e metodologia em JSON</a></p>')
    return pagina("Serviços e gastos", "".join(partes))


def html_temas(d):
    ano = d["ano"]
    contas = d["contas"]
    links = " · ".join(f'<a href="?ano={a}">{a}</a>' if a != ano else f"<b>{a}</b>"
                       for a in d["anos"])
    partes = [f'<h1>Serviços e contas de Taquarituba</h1><nav>Exercício · {links}</nav>']

    def referencia(item, texto):
        return f'<a href="/registro/{item["registro"]}">{esc(texto)}</a>'

    def barra(pct):
        if pct is None:
            return ""
        texto = f"{pct:.2f}%".replace(".", ",")
        return (f'<meter min="0" max="100" value="{pct}" aria-label="{texto}" '
                f'style="width:45%;height:20px"></meter> <b>{texto}</b>')

    if contas:
        if "pago" in contas:
            partes.append(f'<p>Em {ano}, os órgãos municipais declararam '
                          + referencia(contas["pago"], reais(contas["pago"]["medida"]))
                          + ' em pagamentos. Saúde e educação incluem despesas de pessoal. '
                          'Somar essas áreas com a folha contaria parte dos gastos duas vezes.</p>')
        else:
            partes.append("<p>Declaração parcial, sem total de pagamentos disponível.</p>")
        if d["populacao"]:
            partes.append(f'<p class="sub">Médias calculadas com {d["populacao"]} habitantes. '
                          'A comparação com o ano anterior não desconta a inflação.</p>')
        else:
            partes.append('<p>Sem população do mesmo ano para calcular médias.</p>')
        partes.append('<div class="colunas"><section>')
        for k, g in d["grupos"].items():
            partes.append(f'</section><section><h2>{esc(g["titulo"])}</h2>')
            if g["valor"] is None:
                partes.append("<p>Sem pagamento identificado nessa função na declaração. "
                              "Pode haver serviços prestados por outras entidades.</p>")
                continue
            linha = referencia(contas[k], reais(g["valor"]))
            if g["por_habitante"] is not None:
                linha += f' · {reais(g["por_habitante"])} por habitante'
            partes.append(f"<p>{linha}</p>")
            base = "da receita bruta" if k == "uniao_corrente" else "dos pagamentos"
            if g["percentual"] is not None:
                partes.append(f'<div>{barra(g["percentual"])} {base}</div>')
            if g["variacao_pct"] is not None:
                pct = f'{g["variacao_pct"]:+.2f}%'.replace(".", ",")
                real_txt = ""
                if g.get("variacao_real_pct") is not None:
                    rpct = f'{g["variacao_real_pct"]:+.2f}%'.replace(".", ",")
                    real_txt = f" ({rpct} real pelo IPCA médio)"
                partes.append(f'<p class="sub">{pct}{real_txt} em relação a {int(ano)-1}, '
                              f'quando o valor foi {reais(g["anterior"])}.</p>')
            if k == "pessoal":
                partes.append("<p>O total inclui encargos sociais. Veja <a href=\"/servicos#quadro\">servidores por cargo</a>. Não informa "
                              "o salário médio ou o percentual legal de despesa com pessoal.</p>")
            if k == "uniao_corrente":
                partes.append("<p>Repasses brutos, antes das deduções. Os destaques abaixo incluem "
                              "o Fundo de Participação dos Municípios, o SUS e o FNDE.</p>")
            if g["detalhes"]:
                partes.append("<p>Alguns componentes já incluídos no total</p><ul>")
                for chave in g["detalhes"]:
                    item = contas[chave]
                    nome = item["nome"].split("-", 1)[-1].replace("¿", " ").strip()
                    partes.append(f'<li>{esc(nome)} · {referencia(item, reais(item["medida"]))}</li>')
                partes.append("</ul>")
            if k == "uniao_corrente":
                for chave, nome in (("deducao_fundeb", "Dedução para o Fundeb sobre repasses correntes"),
                                    ("uniao_capital", "Repasses de capital, contabilizados à parte")):
                    item = contas.get(chave)
                    valor = referencia(item, reais(item["medida"])) if item else "sem registro"
                    partes.append(f"<p>{nome} · {valor}</p>")
        partes.append("</section><section><h2>Conferência com os pagamentos do TCE</h2>")
        dif = d["diferenca_pago_dca_menos_tce"]
        texto = ("Faltam meses comparáveis para conferir o ano." if dif is None else
                 "Os totais anuais coincidem." if dif == 0 else
                 f"A diferença entre a declaração e o TCE é de {reais(dif)}. Confira os critérios das fontes.")
        partes.append(f'<p>{texto} <a href="/painel?ano={ano}">Consultar meses</a></p>')
        auto = d.get("autonomia_e_investimentos")
        if auto and (auto.get("tributos_proprios") is not None or auto.get("investimentos") is not None):
            partes.append("</section><section><h2>Autonomia fiscal, investimentos e terceiro setor</h2><ul>")
            if auto.get("tributos_proprios") is not None:
                partes.append(f'<li>Tributos próprios (IPTU, ISS, ITBI, taxas) · <b>{reais(auto["tributos_proprios"])}</b>'
                              + (f' ({auto["tributos_pct_corrente"]:.2f}% da receita corrente)'.replace(".", ",") if auto.get("tributos_pct_corrente") is not None else "") + '</li>')
            if auto.get("transferencias_correntes") is not None:
                partes.append(f'<li>Transferências correntes recebidas · <b>{reais(auto["transferencias_correntes"])}</b>'
                              + (f' ({auto["transferencias_pct_corrente"]:.2f}% da receita corrente)'.replace(".", ",") if auto.get("transferencias_pct_corrente") is not None else "") + '</li>')
            if auto.get("investimentos") is not None:
                partes.append(f'<li>Investimentos pagos (obras e equipamentos) · <b>{reais(auto["investimentos"])}</b>'
                              + (f' ({auto["investimentos_pct_pago"]:.2f}% dos pagamentos)'.replace(".", ",") if auto.get("investimentos_pct_pago") is not None else "") + '</li>')
            if auto.get("terceiro_setor") is not None:
                partes.append(f'<li>Transferências a entidades sem fins lucrativos · <b>{reais(auto["terceiro_setor"])}</b>'
                              + (f' ({auto["terceiro_setor_pct_pago"]:.2f}% dos pagamentos)'.replace(".", ",") if auto.get("terceiro_setor_pct_pago") is not None else "") + '</li>')
            if auto.get("operacoes_credito"):
                partes.append(f'<li>Operações de crédito (empréstimos) · <b>{reais(auto["operacoes_credito"])}</b></li>')
            partes.append("</ul>")
        partes.append("</section></div>")
        if d.get("funcoes_pagas"):
            partes.append("<details><summary>Pagamentos por todas as funções orçamentárias</summary><table><tr><th>Função</th><th class='n'>Pago</th><th class='n'>% do total</th></tr>")
            for fn in d["funcoes_pagas"]:
                pct_f = f'{fn["percentual"]:.2f}%'.replace(".", ",") if fn["percentual"] is not None else "—"
                partes.append(f'<tr><td><a href="/registro/{fn["registro"]}">{esc(fn["nome"])}</a></td><td class="n">{reais(fn["valor"])}</td><td class="n">{pct_f}</td></tr>')
            partes.append("</table></details>")
        fisc = d.get("fiscal") or {}
        if fisc:
            partes.append(f'<h2>Limites fiscais (RGF) e execução orçamentária (RREO) · {ano}</h2><table><tr><th>Indicador</th><th class="n">Valor</th></tr>')
            ordem_f = ("rcl_ajustada", "dtp", "dtp_pct_rcl", "divida_consolidada", "divida_consolidada_liquida",
                       "dcl_pct_rcl", "caixa_bruto", "passivo_atuarial_rpps", "loa_dotacao_inicial",
                       "loa_dotacao_atualizada", "rreo_receita_realizada", "rreo_despesa_empenhada", "rreo_despesa_paga")
            for kf in ordem_f:
                it = fisc.get(kf)
                if not it:
                    continue
                val_txt = f'{it["medida"]:.2f}%'.replace(".", ",") if it.get("unidade") == "%" else reais(it["medida"])
                partes.append(f'<tr><td><a href="/registro/{it["registro"]}">{esc(it["nome"])}</a></td><td class="n">{val_txt}</td></tr>')
            partes.append("</table>")
        em = d.get("emendas_federais")
        if em:
            if em["total_pago"] is not None:
                tot_txt = f'<b>{reais(em["total_pago"])}</b>'
            else:
                tot_txt = (f'pelo menos <b>{reais(em["total_conhecido"])}</b> (total incompleto: '
                           f'{em["registros_sem_valor"]} lançamento(s) sem valor na origem)')
            partes.append(f'<h2>Emendas parlamentares federais pagas em {ano}</h2><p>Total pago a favorecidos no município · {tot_txt} ({em["registros"]} lançamentos na CGU).</p><ul>')
            for au in em["por_autor"][:10]:
                v_txt = reais(au["valor"]) if au["valor"] is not None else f'pelo menos {reais(au["valor_conhecido"])}'
                partes.append(f'<li>{esc(au["autor"])} · {v_txt}</li>')
            partes.append("</ul>")
    else:
        partes.append(f'<p>Sem declaração anual disponível para {ano or "consulta"}.</p>')

    for k, dif in d["diferenca_repasses_dca_menos_entradas_tce"].items():
        nome = "Repasses correntes" if k == "uniao_corrente" else k.upper()
        partes.append(f'<div>{nome} · diferença entre valor bruto declarado e entradas '
                      f'positivas do TCE em {ano} · {reais(dif)}</div>')
    partes.append('<p><a href="/painel">Acompanhar os repasses mensais mais recentes</a></p>')
    e = d["esgotamento"]
    if e:
        categorias = e["categorias"]
        partes.append(f'<h2>Como o esgoto era destinado no Censo de {e["ano"]}?</h2>')
        if "46292" in categorias:
            total = categorias["46292"]
            partes.append(f'<p>{esc(e["universo"])} · {referencia(total, total["medida"])} pessoas. '
                          'A ligação à rede não comprova tratamento do esgoto.</p>')
        for codigo, item in categorias.items():
            if codigo in ("46292", "72110", "72111"):
                continue
            partes.append(f'<div>{esc(item["nome"])} · {referencia(item, item["medida"])} pessoas'
                          f'<br>{barra(item["percentual"])}</div>')
    else:
        partes.append("<p>Sem dados censitários de esgoto.</p>")
    consulta = f"?ano={ano}" if ano else ""
    partes.append(f'<p><a href="/api/temas{consulta}">Consultar indicadores em JSON</a></p>')
    return pagina("Por tema", "".join(partes))


def html_painel(d):
    ano = d["ano"]
    links = " · ".join(f'<a href="?ano={a}">{a}</a>' if a != ano else f"<b>{a}</b>"
                       for a in d["anos"])
    corpo = [f"""<h1>Taquarituba em {ano}</h1>
        {GUIA_RESUMOS}
        <p><a href="/temas">Ver os últimos dados de saúde, educação, saneamento, pessoal e repasses</a></p>
        <details open><summary>Escolher ano</summary>{links}</details>
        <div class="colunas"><h2>Quem mora aqui e quanto a cidade produz</h2>"""]
    for chave, nome in (("censo", "Habitantes no Censo"), ("estimativa", "Habitantes estimados"),
                        ("pib", "PIB anual")):
        item = d["ibge"].get(chave)
        if item:
            v = item["medida"]
            texto = reais(v) if chave == "pib" else f"{v:,}".replace(",", ".")
            corpo.append(f'<div>{nome} · <a href="/registro/{item["registro"]}">{texto}</a></div>')
    if d.get("pib_real"):
        corpo.append(f'<div>PIB real (em reais de {esc(d["pib_real"]["base_ano"])} pelo IPCA médio) · <b>{reais(d["pib_real"]["valor"])}</b></div>')
    if not d["populacao"]:
        corpo.append("<p>Sem população para este ano. O cálculo por habitante fica em aberto.</p>")
    corpo.append('<p class="sub">O PIB mede a produção da economia local. A arrecadação municipal '
                 'é o dinheiro que entrou nos órgãos públicos. '
                 '<a href="/fonte/ibge_cidade">Ver série do IBGE</a></p>')
    if "pib" not in d["ibge"]:
        corpo.append("<p>PIB indisponível para este ano no acervo.</p>")
    t = d["totais"]
    n = len(d["meses_comuns"])
    corpo.append(f"<h2>Quanto entrou e quanto foi pago · {n} de 12 meses comparáveis</h2>")
    if 0 < n < 12:
        corpo.append(f'<p><strong>Totais parciais de {ano}.</strong> Meses incluídos · '
                     + ", ".join(mes_br(m) for m in d["meses_comuns"]) + '.</p>')
    if n < 12:
        corpo.append('<p class="sub">A ausência de dados não indica valor zero. '
                     '<a href="/atualizacoes">Conferir a cobertura das coletas</a>.</p>')
    if t:
        corpo.append(f'<p>Entraram <b>{reais(t["receita"])}</b> e foram pagos <b>{reais(t["pago"])}</b>.</p>')
        if t["pago_por_habitante"] is not None:
            corpo.append(f'<p>Isso equivale a <b>{reais(t["pago_por_habitante"])}</b> por habitante '
                         'no período. É uma média para comparar a escala dos gastos.</p>')
    else:
        corpo.append("<p>Ainda não há meses com as duas séries para comparar.</p>")
    corpo.append(f'<p class="sub">{esc(d["metodo"])} A diferença entre entradas e pagamentos '
                 'não indica o saldo em caixa.</p>')
    sa = d.get("serie_anual") or []
    g = graficos.colunas([r["ano"] for r in sa],
                         [("Receita", [r["receita"] for r in sa]), ("Pago", [r["pago"] for r in sa])],
                         dinheiro=True, legenda="Receita e pagamentos por ano, em reais de cada ano")
    graf_anual = ""
    if g:
        fora = d.get("serie_anual_anos_incompletos") or {}
        nota = ("Só entram anos com os 12 meses nas duas séries. Valores sem correção pela inflação."
                + (" Ficaram fora: " + ", ".join(f"{a} ({n} meses)" for a, n in fora.items()) + "." if fora else ""))
        graf_anual = f'<div>{g}<p class="sub">{esc(nota)}</p></div>'
    rep = d["repasses_correntes"]
    if rep:
        corpo.append(f'<h2>Quanto veio da União em repasses correntes?</h2>'
                     f'<p>{len(rep["meses"])} meses com registros em {ano}. {esc(rep["metodo"])}</p>')
        for chave, nome in (("total", "Total"), ("fpm", "Fundo de Participação dos Municípios"),
                            ("sus", "Sistema Único de Saúde"), ("fnde", "Fundo Nacional de Desenvolvimento da Educação")):
            item = rep["totais"].get(chave)
            if item:
                corpo.append(f'<p><b>{nome} · {reais(item["liquido"])}</b><br>'
                             f'Entradas {reais(item["entradas"])} · ajustes negativos {reais(item["negativos"])}</p>')
        corpo.append("<details><summary>Conferir repasses líquidos por mês</summary>")
        for mes, itens in rep["meses"].items():
            corpo.append(f'<div>{mes} · {reais(itens["total"]["liquido"])}</div>')
        corpo.append("</details>")
    comp = d["comparacao_nominal"]
    if comp:
        corpo.append(f'<h2>O que mudou de {int(ano)-1} para {ano}?</h2>'
                     f'<p class="sub">Meses comparados nos dois anos · {", ".join(comp["meses"])}. '
                     'Valores sem correção pela inflação.</p>')
        for k, nome in (("receita", "Receita"), ("pago", "Pagamentos")):
            par = comp[k]
            pct = par["variacao_pct"]
            variacao = f" ({pct:+.2f}%)".replace(".", ",") if pct is not None else ""
            corpo.append(f'<div>{nome} · de {reais(par["anterior"])} para '
                         f'<b>{reais(par["atual"])}{variacao}</b></div>')
    corpo.append("</div>")
    if any(m["receita"] is not None or m["pago"] is not None
           or "valor_ausente" in m.get("situacao", {}).values() for m in d["meses"]):
        corpo.append('<h2>Mês a mês e ano a ano</h2><div class="par"><div>' + graficos.colunas(
            [m["mes"][5:] for m in d["meses"]],
            [("Receita", [m["receita"] for m in d["meses"]]), ("Pago", [m["pago"] for m in d["meses"]])],
            dinheiro=True, legenda=f"Receita e pagamentos por mês de {ano}", tabela=False))
        corpo.append("""<p class="sub">Confira os valores abaixo para distinguir zero de dados ausentes.
            Clique nos valores abaixo para conferir os registros. Meses com lacunas ficam fora dos totais.</p></div>"""
                     + graf_anual + '</div><div class="grade">')
        graf_anual = ""
        for m in d["meses"]:
            mes = m["mes"]
            corpo.append(f'<div style="padding:10px 0;border-top:1px solid #ddd"><b>{mes[5:]}/{ano}</b>')
            for k, nome, filtro in (
                    ("receita", "Receita", "tce_receitas"),
                    ("pago", "Pago", "tce_despesas&amp;evento=Valor+Pago")):
                v = m[k]
                url = f"/busca?escopo={mes}&amp;fonte={filtro}"
                if v is None:
                    if m.get("situacao", {}).get(k) == "valor_ausente":
                        corpo.append(f'<div class="sub">{nome} · <a href="{url}">há registros sem valor informado</a></div>')
                    else:
                        corpo.append(f'<div class="sub">{nome} · sem registros no acervo</div>')
                    continue
                corpo.append(f'<div>{nome} · <a href="{url}">{reais(v)}</a></div>')
            corpo.append("</div>")
        corpo.append("</div>")
    if graf_anual:
        corpo.append("<h2>Ano a ano</h2>" + graf_anual)
    if t:
        corpo.append("<h2>Quem fez os pagamentos nos meses comparáveis?</h2>")
        for orgao, valor in t["pago_por_orgao"].items():
            corpo.append(f"<p>{esc(orgao)} · <b>{reais(valor)}</b></p>")
    corpo.append(f'<p><a href="/api/painel?ano={ano}">Baixar dados em JSON</a></p>')
    return pagina("Cidade em números", "".join(corpo))


def html_inicio(con, p, base=""):
    fontes = info_fontes(con)
    por_id = {f["id"]: f for f in fontes}
    com_dados = [f for f in fontes if f["itens"]]
    agrupadas = {i for _, _, ids in GRUPOS for i in ids}
    grupos = [(a, nome, [por_id[i] for i in ids if i in por_id]) for a, nome, ids in GRUPOS]
    grupos.append(("outras", "Outras", [f for f in fontes if f["id"] not in agrupadas]))
    grupos = [g for g in grupos if g[2]]
    corpo = ["""<div class="capa">
             <h1>O que você procura em Taquarituba?</h1>
             <form action="/busca" role="search"><input type="search" name="q" aria-label="Buscar no acervo"
             placeholder="Ex. merenda, fornecedor ou CNPJ"><button>Buscar</button></form>""",
             '<figure class="vista"><img src="/estatico/vista.jpg" width="1600" height="414" '
             'alt="Vista de Taquarituba: lago com pista de caminhada, árvores e a cidade ao fundo">'
             f'<figcaption>{esc(IMAGENS[1][0])}. Foto de José Reynaldo da Fonseca, '
             f'<a href="{IMAGENS[1][2]}">Wikimedia Commons</a>, CC BY 2.5.</figcaption></figure>',
             "<div id='como-navegar'>"]
    for url, titulo, detalhe in [
            ("/painel", "Cidade em números", "População, receitas e pagamentos"),
            ("/compras", "Compras e contratos", "Licitações, fornecedores e aditivos"),
            ("/temas", "Gastos por área", "Saúde, educação e saneamento"),
            ("/servicos", "Serviços públicos", "Matrículas, consultas e servidores"),
            ("/regiao", "Comparar cidades", "Itaí, Fartura e Taguaí"),
            ("/atualizacoes", "Atualizações", "O que mudou no acervo")]:
        corpo.append(f"<a href='{url}'>{titulo}<small>{detalhe}</small></a>")
    corpo.append("</div><details id='colecoes'><summary>Ver todas as coleções "
                 f"({len(com_dados)} de {len(fontes)} com dados)</summary>")
    corpo.append("<div class='colunas'>")
    for a, nome, fs in grupos:
        corpo.append(f"<section><h3 id='{a}'>{esc(nome)}</h3><ol class='lista'>")
        for f in fs:
            per = f"de {data_br(f['data_mais_antiga'])} a {data_br(f['data_mais_recente'])}" if f["data_mais_antiga"] else ""
            if not f["itens"]:
                corpo.append(f"<li class='vazio'><div class='linha1'>{esc(f['publicador'])} · ainda sem dados</div>"
                             f"<a href='/fonte/{f['id']}'>{esc(f['nome'])}</a></li>")
                continue
            corpo.append(
                f"<li><span class='valor'>{f['itens']:,} itens</span>".replace(",", ".") +
                f"<div class='linha1'>{esc(f['publicador'])}{' · ' + per if per else ''}</div>"
                f"<a href='/fonte/{f['id']}'>{esc(f['nome'])}</a><div class='meta'>{esc(f['descricao'])} "
                f"Última coleta: {data_br(f['ultima_coleta']) or 'nunca'}.</div></li>")
        corpo.append("</ol></section>")
    corpo.append("</div>")
    corpo.append("</details></div>")
    ld = {"@context": "https://schema.org", "@type": "DataCatalog", "name": TITULO, "description": DESCRICAO,
          "url": base + "/", "inLanguage": "pt-BR", "isAccessibleForFree": True,
          "spatialCoverage": {"@type": "City", "name": "Taquarituba, São Paulo, Brasil", "identifier": "IBGE 3553807"},
          "dataset": [{"@type": "Dataset", "name": f["nome"], "identifier": f["id"], "description": f["descricao"],
                       "creator": {"@type": "Organization", "name": f["publicador"]},
                       "url": f"{base}/fonte/{f['id']}",
                       "distribution": {"@type": "DataDownload", "encodingFormat": "application/json",
                                        "contentUrl": f"{base}/api/registros?fonte={f['id']}"}} for f in com_dados]}
    cabeca = '\n<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"
    return pagina("Início", "".join(corpo), cabeca)


def sitemap_xml(con, base):
    urls = ["/"] + [u for u, *_ in GUIA] + ["/llms.txt"] + [f"/fonte/{f}" for f in FONTES]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"<url><loc>{esc(base + u)}</loc></url>\n" for u in urls) + "</urlset>\n")


def robots_txt(base):
    return (f"# Dados públicos, leitura livre para pessoas, buscadores e agentes de IA.\n"
            f"# Guia para agentes: {base}/llms.txt · API: {base}/api · Código: {REPO}\n"
            f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n")


TEXTO_ESTADO = {
    "falhou": "A última tentativa de coleta desta fonte falhou",
    "atenção": "A última coleta desta fonte veio incompleta ou foi recusada pela conferência de formato",
    "atrasada": "Esta fonte está sem coleta concluída além do prazo esperado",
    "sem coleta": "Esta fonte ainda não foi coletada",
}


def mes_br(mes):
    return f"{mes[5:7]}/{mes[:4]}" if mes else "Sem registros mensais"


def aviso_saude(con, fid):
    if fid in SOMENTE_HISTORICO:
        return '<p class="sub">Coleção histórica sem atualização automática. <a href="/regiao">Comparar indicadores municipais</a></p>'
    s = next((x for x in saude(con)["fontes"] if x["id"] == fid), None)
    periodo = (f'<p>Última competência com registros na coleção · <strong>{mes_br(s["ultima_competencia"])}</strong>. '
               'O mês pode estar incompleto.</p>' if s and s.get("ultima_competencia") else "")
    if not s or s["estado"] not in RUINS:
        return periodo
    quando = f' em {data_br(s["ultima_tentativa"])}' if s["ultima_tentativa"] and s["estado"] != "atrasada" else ""
    boa = (f' Os dados abaixo são os da última coleta boa, de {data_br(s["ultima_coleta_boa"])}.'
           if s["ultima_coleta_boa"] else "")
    ver = f' <a href="/atualizacoes/{s["ultima_execucao"]}">Ver o que houve</a>.' if s["ultima_execucao"] else ""
    return periodo + f'<p class="alerta">{TEXTO_ESTADO[s["estado"]]}{quando}.{boa}{ver}</p>'


def html_saude(d):
    mensais = [x for x in d["fontes"] if "ultima_competencia" in x]
    cobertura = ""
    if mensais:
        cobertura = ('<h2>Até que mês há dados de Taquarituba?</h2>'
                     '<p>A coleta pode estar em dia mesmo quando a fonte ainda não publicou o mês mais recente. '
                     'A última competência pode estar incompleta e pode haver lacunas anteriores.</p>'
                     + inicio_tabela("Cobertura mensal de Taquarituba",
                                     ["Fonte", "Última competência com registros", "Última tentativa de coleta", "Situação"]))
        for x in mensais:
            dia = data_br((x["ultima_tentativa"] or "")[:10]) or "—"
            cobertura += (f'<tr><th scope="row"><a href="/fonte/{x["id"]}">{esc(x["nome"])}</a></th>'
                          f'<td>{mes_br(x["ultima_competencia"])}</td><td>{dia}</td><td>{esc(x["estado"])}</td></tr>')
        cobertura += "</tbody></table></div>"
    ruins = [x for x in d["fontes"] if x["estado"] in RUINS]
    if not ruins:
        return (f'<p class="ok">As {len(d["fontes"])} fontes estão com a última coleta concluída e em dia. '
                '<a href="/api/saude">Situação em JSON</a></p>' + cobertura + '<h2>Todas as coletas</h2>')
    t = [f'<h2>Fontes que pedem atenção ({len(ruins)} de {len(d["fontes"])})</h2>'
         '<p class="sub">Quando a coleta de uma fonte falha ou é recusada, o site continua mostrando a última coleta boa. '
         '<a href="/api/saude">Situação em JSON</a></p>'
         "<table><tr><th>fonte</th><th>situação</th><th>última coleta boa</th><th>o que houve</th></tr>"]
    for x in ruins:
        msg = (x["mensagem"] or "").split("\n")[0][:220]
        ver = f'<a href="/atualizacoes/{x["ultima_execucao"]}">#{x["ultima_execucao"]}</a> ' if x["ultima_execucao"] else ""
        t.append(f'<tr><td><a href="/fonte/{x["id"]}">{esc(x["nome"])}</a></td><td class="alerta">{esc(x["estado"])}</td>'
                 f'<td>{data_br(x["ultima_coleta_boa"]) if x["ultima_coleta_boa"] else "nunca"}</td><td>{ver}{esc(msg)}</td></tr>')
    return "".join(t) + "</table>" + cobertura + "<h2>Todas as coletas</h2>"


def html_fonte(con, fid, p):
    f = FONTES.get(fid)
    if not f:
        return None
    p = {**p, "fonte": fid}
    por_ano = [g for g in resumo(con, {**p, "agrupar": "ano", "limite": str(LIMITE_MAX)})["grupos"]
               if g["grupo"] and re.fullmatch(r"[12][0-9]{3}", g["grupo"])]
    anos_g = [str(a) for a in range(int(por_ano[0]["grupo"]), int(por_ano[-1]["grupo"]) + 1)] if por_ano else []
    if len(anos_g) > 60:
        anos_g = []
    itens_g = {g["grupo"]: g["itens"] for g in por_ano}
    graf = graficos.colunas(anos_g, [("Itens", [itens_g.get(a, 0) for a in anos_g])], inteiro=True,
                            legenda="Itens no acervo por ano da data do registro" + (" (com os filtros abaixo)" if len(p) > 1 else ""))
    if graf and (fid == "tce_receitas" or p.get("evento") == "Valor Pago"):
        soma_g = {g["grupo"]: g["total"] for g in por_ano}
        graf += graficos.colunas(anos_g, [("Soma", [soma_g.get(a) for a in anos_g])], dinheiro=True,
                                 legenda="Soma dos valores por ano. O ano corrente ainda está incompleto")
    return pagina(f.nome, f"<h1>{esc(f.nome)}</h1>{aviso_saude(con, fid)}<p class='sub'>{esc(f.publicador)} · atualização na origem: "
                          f"{esc(f.periodicidade)}</p><p>{esc(f.descricao)}</p>"
                  + f'<div class="par">{graf}</div>' + form_filtros(p, fid) + lista_html(con, p, fid),
                  trilha=[("/", "Início"), ("/#colecoes", "Coleções")])


def html_busca(con, p):
    if p.get("fonte") in so_comparacao():
        p = {k: v for k, v in p.items() if k != "fonte"}
    return pagina("Buscar", "<h1>Buscar no acervo</h1>"
                  '<p class="sub">A busca traz só registros de Taquarituba. As cidades vizinhas entram apenas em '
                  '<a href="/regiao">Comparar cidades</a>.</p>' + form_filtros(p) + lista_html(con, p))


def html_registro(con, rid, base=""):
    r = con.execute("SELECT r.*, v.dados FROM registros r JOIN versoes v ON v.hash=r.hash WHERE r.id=?", (rid,)).fetchone()
    if not r:
        return None
    d = json.loads(r["dados"])
    f = FONTES.get(r["fonte"])
    linhas = []
    primeiro = ["data", "valor", "orgao", "pessoa", "evento", "objeto", "modalidade", "situacao"]
    nomes = {"orgao": "órgão", "pessoa": "fornecedor / contratado", "situacao": "situação"}
    for k in primeiro + sorted(k for k in d if k not in primeiro):
        v = d.get(k)
        if v in (None, "") or k == "titulo":
            continue
        rot = esc(nomes.get(k, k.replace("_", " ")))
        if (k == "valor" or k.startswith("valor_")) and isinstance(v, (int, float)):
            v = reais(v)
        elif k == "data" or k.startswith(("vigencia_", "publicado_", "atualizado_", "abertura_", "encerramento_")):
            v = data_br(v)
        if k in ("link", "sistema_origem", "painel") and url_segura(v):
            linhas.append(f'<dt>{rot}</dt><dd><a href="{esc(url_segura(v))}" rel="noopener noreferrer">{esc(v)}</a></dd>')
        else:
            linhas.append(f"<dt>{rot}</dt><dd>{esc(v)}</dd>")
    hist = historico(con, rid)
    hl, anterior = [], {}
    for h in hist:
        det = ""
        if h["tipo"] == "alterado" and h["dados"]:
            det = "<br>" + "<br>".join(f"<code>{esc(k)}</code>: {esc(a)} → {esc(b)}" for k, a, b in diferencas(anterior, h["dados"]))
        hl.append(f"<tr><td>{data_br(h['quando'])}</td><td><a href='/atualizacoes/{h['execucao']}'>#{h['execucao']}</a></td>"
                  f"<td>{h['tipo']}{det}</td><td><code>{esc((h['hash_depois'] or '')[:16])}</code></td></tr>")
        if h["dados"]:
            anterior = h["dados"]
    aviso = "<p class='erro'>Este item não aparece mais na fonte de origem. Mantido aqui como registro histórico.</p>" if r["removido"] else ""
    rel = relacionados(con, r)
    if rel and r["fonte"] == "tce_despesas_detalhe":
        aviso += ("<p class='meta'>Outros eventos do mesmo empenho neste ano (empenho, reforço, anulação, liquidação "
                  "e pagamento são etapas do mesmo gasto e não se somam): " + ", ".join(
                      f"<a href='/registro/{x['id']}'>#{x['id']}</a> {esc(x['evento'])} {data_br(x['data'])} {reais(x['valor'])}"
                      + (" (removido)" if x["removido_na_origem"] else "") for x in rel) + "</p>")
    elif rel:
        aviso += ("<p class='meta'>Outros lançamentos do mesmo empenho, evento e mês. Podem ser parcelas distintas "
                  "ou, quando um deles aparece como removido, uma correção de data ou valor feita na origem "
                  "(a chave do TCE inclui data e valor): " + ", ".join(
                      f"<a href='/registro/{x['id']}'>#{x['id']}</a> {reais(x['valor'])}"
                      + (" (removido)" if x["removido_na_origem"] else "") for x in rel) + "</p>")
    corpo = (f"<h1>{esc(d.get('titulo'))}</h1>{aviso}<dl>{''.join(linhas)}</dl>"
             f"<h2>Histórico deste item</h2><table><tr><th>quando</th><th>coleta</th><th>o que houve</th><th>hash da versão</th></tr>"
             f"{''.join(hl)}</table>"
             f"<p class='meta'>Chave na origem: <code>{esc(r['chave'])}</code> · "
             f"<a href='/api/registros/{rid}'>ver em JSON</a></p>"
             f"<h2>Como citar</h2><p class='meta'>{esc(citacao(r, base))}</p>")
    return pagina(d.get("titulo") or "Registro", corpo,
                  trilha=[("/", "Início"), ("/#colecoes", "Coleções"), (f"/fonte/{r['fonte']}", f.nome if f else r["fonte"])])


def tabela_execucoes(linhas):
    t = ["<table><tr><th>#</th><th>quando</th><th>fonte</th><th>situação</th><th class='n'>lidos</th>"
         "<th class='n'>novos</th><th class='n'>alterados</th><th class='n'>removidos</th></tr>"]
    for e in linhas:
        nome = FONTES[e["fonte"]].nome if e["fonte"] in FONTES else e["fonte"]
        t.append(f"<tr><td><a href='/atualizacoes/{e['id']}'>{e['id']}</a></td><td>{data_br(e['inicio'])}</td>"
                 f"<td>{esc(nome)}</td><td class='{esc(e['status'])}'>{esc(e['status'])}</td><td class='n'>{e['lidos']}</td>"
                 f"<td class='n'>{e['novos']}</td><td class='n'>{e['alterados'] + e['reaparecidos']}</td>"
                 f"<td class='n'>{e['removidos']}</td></tr>")
    return "".join(t) + "</table>"


def html_atualizacoes(con, p):
    pag = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
    linhas = con.execute("SELECT * FROM execucoes ORDER BY id DESC LIMIT ? OFFSET ?", (POR_PAGINA, (pag - 1) * POR_PAGINA)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM execucoes").fetchone()[0]
    nav = '<div class="pag">' + (f'<a href="?pagina={pag - 1}">← mais novas</a>' if pag > 1 else "") + \
          (f'<a href="?pagina={pag + 1}">mais antigas →</a>' if pag * POR_PAGINA < total else "") + "</div>"
    corpo = ("<h1>Registro de atualizações</h1><p>Cada coleta vira uma linha aqui, com o que entrou, mudou ou sumiu da origem. "
             "As linhas são encadeadas: o selo (hash SHA-256) de cada coleta inclui o selo da anterior, então qualquer "
             "edição posterior no histórico quebra a cadeia. <a href='/api/auditoria/verificar'>Conferir a cadeia agora</a>.</p>"
             + (html_saude(saude(con)) if pag == 1 else "") + tabela_execucoes(linhas) + nav)
    return pagina("Atualizações", corpo)


def html_execucao(con, eid, p):
    e = con.execute("SELECT * FROM execucoes WHERE id=?", (eid,)).fetchone()
    if not e:
        return None
    pag = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
    tipo = p.get("tipo")
    w, a = "WHERE e.execucao_id=?", [eid]
    if tipo:
        w += " AND e.tipo=?"; a.append(tipo)
    evs = con.execute(f"SELECT e.tipo, r.id, r.titulo, r.valor, r.data FROM eventos e JOIN registros r ON r.id=e.registro_id "
                      f"{w} ORDER BY e.id LIMIT ? OFFSET ?", [*a, POR_PAGINA, (pag - 1) * POR_PAGINA]).fetchall()
    n = con.execute(f"SELECT COUNT(*) FROM eventos e {w}", a).fetchone()[0]
    brutos = json.loads(e["brutos"])
    dl = "".join(f"<dt>{k}</dt><dd>{esc(v)}</dd>" for k, v in (
        ("fonte", FONTES[e["fonte"]].nome if e["fonte"] in FONTES else e["fonte"]), ("início", data_br(e["inicio"])),
        ("fim", data_br(e["fim"])), ("situação", e["status"]), ("períodos consultados", ", ".join(json.loads(e["escopos"]))),
        ("lidos", e["lidos"]), ("novos", e["novos"]), ("alterados", e["alterados"]), ("reaparecidos", e["reaparecidos"]),
        ("removidos", e["removidos"]), ("mensagem", e["mensagem"] or "—")))
    selos = (f"<dt>hash dos eventos</dt><dd><code>{e['hash_eventos']}</code></dd>"
             f"<dt>selo da anterior</dt><dd><code>{e['hash_anterior']}</code></dd>"
             f"<dt>selo desta coleta</dt><dd><code>{e['hash']}</code></dd>")
    tb = "".join(f"<tr><td>{esc(b['escopo'])}</td><td class='n'>{b['bytes']:,}</td><td><code>{esc(b['sha256'])}</code></td></tr>".replace(",", ".")
                 for b in brutos)
    filtros = " · ".join(f"<a href='?tipo={t}'>{t}</a>" for t in ("novo", "alterado", "removido", "reaparecido"))
    lis = "".join(f"<li><span class='valor'>{reais(v['valor'])}</span><div class='linha1'>{esc(v['tipo'])} · {data_br(v['data'])}</div>"
                  f"<a href='/registro/{v['id']}'>{esc(v['titulo'])}</a></li>" for v in evs)
    nav = '<div class="pag">' + (f'<a href="{qs(p, pagina=pag - 1)}">← anterior</a>' if pag > 1 else "") + \
          f"<span>{n} eventos</span>" + (f'<a href="{qs(p, pagina=pag + 1)}">próxima →</a>' if pag * POR_PAGINA < n else "") + "</div>"
    corpo = (f"<h1>Coleta #{eid}</h1><dl>{dl}{selos}</dl>"
             f"<h2>Arquivos brutos guardados</h2><p class='meta'>Resposta original da fonte, guardada sem alteração "
             f"no servidor (pasta dados/), com o SHA-256 abaixo.</p><table><tr><th>período</th><th class='n'>bytes</th><th>sha256</th></tr>{tb}</table>"
             f"<h2>O que mudou</h2><p class='meta'>Filtrar: {filtros} · <a href='/atualizacoes/{eid}'>todos</a></p>"
             f"<ol class='lista'>{lis}</ol>{nav}<p class='meta'><a href='/api/execucoes/{eid}'>ver em JSON</a></p>")
    return pagina(f"Coleta #{eid}", corpo, secao="/atualizacoes", trilha=[("/", "Início"), ("/atualizacoes", "Atualizações")])


ROTULOS = {"id_registro": "Registro", "pago": "Pago por data", "mes": "Mês", "orgao": "Órgão",
           "cnpj": "CNPJ", "preco_unitario": "Preço unitário", "dias_ate_fim": "Dias até o fim",
           "diferenca": "Diferença", "percentual_pago": "Pago sobre a dotação (%)", "id": "Identificador",
           "compra": "Compra", "ano": "Ano", "variacao_pct": "Variação (%)", "area": "Área",
           "metodo": "Método", "participacao_pct": "Participação (%)", "precos": "Preços",
           "posicao_taquarituba": "Posição de Taquarituba", "media": "Média", "periodo": "Período",
           "serie": "Série", "historico": "Histórico", "verificacoes": "Verificações",
           "preco": "Preço", "descricao": "Descrição", "ajuste_data_competencia": "Competência menos data",
           "titulo": "Título", "matriculas_infantil": "Matrículas na educação infantil",
           "educacao_infantil_por_matricula": "Educação infantil por matrícula",
           "atencao_basica_por_consulta": "Atenção básica por consulta",
           "populacao": "População", "maiores_variacoes_com_cnpj_nos_dois_meses": "Maiores variações entre CNPJs presentes nos dois meses"}
MONETARIOS = set("""pago pago_confirmado pago_competencia receita_competencia diferenca_fluxos ajuste_data_competencia
                 mesmo_mes_anterior anterior diferenca valor valor_inicial valor_global valor_acrescido
                 global_publicado total_homologado total_pago maximo minimo mediana dotacao_inicial dotacao_atualizada
                 receita_prevista receita_realizada por_habitante educacao_infantil_por_matricula
                 atencao_basica_por_consulta""".split())


def rotulo(k):
    return ROTULOS.get(k, k.replace("_", " ").capitalize().replace(" pct", " (%)"))


def valor_analise(k, v):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "Sim" if v else "Não"
    if isinstance(v, dict):
        return campos_analise(v)
    if isinstance(v, list):
        return esc(", ".join(map(str, v)))
    if k in ("registro", "id_registro", "registro_id") and isinstance(v, int):
        return f'<a href="/registro/{v}">{v}</a>'
    if k in ("data", "fim", "de", "ate", "data_assinatura", "vigencia_inicio", "vigencia_fim", "fim_informado"):
        return esc(data_br(v))
    if k == "execucao" and isinstance(v, int):
        return f'<a href="/atualizacoes/{v}">{v}</a>'
    if k in ("link", "fontes") and url_segura(v):
        return f'<a href="{esc(v)}">Consultar fonte</a>'
    if k in ("compra", "outra_compra", "licitacao_id", "contrato", "cnpj", "preco", "relatorio"):
        rota = {"cnpj": "/analises/fornecedores", "contrato": "/analises/contratos",
                "preco": "/analises/precos", "relatorio": "/analises/relatorios"}.get(k, "/ficha")
        return f'<a href="{rota}{esc(qs({}, id=v))}">{esc(v)}</a>'
    if isinstance(v, (float, int)) and k in MONETARIOS:
        return reais(v)
    if isinstance(v, float):
        return esc(str(v).replace(".", ","))
    return esc(v)


def campos_analise(d):
    campos, tabelas = [], []
    for k, v in d.items():
        if isinstance(v, list) and (not v or isinstance(v[0], dict)):
            if not v:
                tabelas.append(f'<p class="meta">{esc(rotulo(k))} · sem registros vinculados</p>')
                continue
            colunas = list(dict.fromkeys(c for r in v for c in r))
            cab = inicio_tabela(rotulo(k), [rotulo(c) for c in colunas])
            linhas = "".join("<tr>"+"".join(f"<td>{valor_analise(c, r.get(c))}</td>" for c in colunas)+"</tr>" for r in v)
            tabelas.append(f'<details{" open" if len(v) <= 20 else ""}><summary>{esc(rotulo(k))} ({len(v)})</summary>'
                           f'{cab}{linhas}</tbody></table></div></details>')
        else:
            campos.append(f'<tr><th scope="row">{esc(rotulo(k))}</th><td>{valor_analise(k, v)}</td></tr>')
    return ('<table class="valores">'+ "".join(campos) + "</table>" if campos else "") + "".join(tabelas)


def prefixar_links_analise(d, prefixo):
    """Ajusta os links da resposta da API sem alterar os arquivos publicados."""
    if not prefixo:
        return
    if "consultas" in d:
        for chave in ("pacote", "banco"):
            d[chave] = prefixo + d[chave]
        for consulta in d["consultas"].values():
            consulta["url"] = prefixo + consulta["url"]
        return
    d["url"] = prefixo + d["url"]
    registros = [d["dados"]] if "dados" in d else d["resultados"]
    for registro in registros:
        for item in (registro, *registro.get("serie", [])):
            fonte = item.get("fontes")
            if isinstance(fonte, str) and fonte.startswith(("/servicos?", "/regiao?", "/compras?")):
                item["fontes"] = prefixo + fonte


def html_analises(tipo, d, p):
    titulo = d.get("titulo", "Análises de Taquarituba")
    partes = []
    if not tipo:
        partes.append('<h1>Análises de Taquarituba</h1><div id="como-navegar">')
        for k, a in d["consultas"].items():
            partes.append(f'<a href="/analises/{k}">{esc(a["titulo"])}<small>{a["registros"]} registros</small></a>')
        partes.append('</div><p><a href="/dados/analises.zip">Baixar tabelas e séries (CSV e JSONL)</a> · '
                      '<a href="/dados/analises.sqlite">Banco de análises (SQLite)</a></p>')
    else:
        partes.append('<p class="trilha"><a href="/analises">Análises</a> › '
                      f'<a href="/analises/{tipo}">{esc(titulo)}</a></p>')
        if "dados" in d:
            r = d["dados"]
            partes.append(f'<h1>{esc(r["titulo"])}</h1><p>{esc(r["resumo"])}</p><p class="meta">{esc(d["metodo"])}</p>')
            partes.append(campos_analise({k: v for k, v in r.items() if k not in ("titulo", "resumo", "id")}))
        else:
            partes.append(f'<h1>{esc(titulo)}</h1><p>{esc(d["metodo"])}</p><form class="filtros">'
                          f'<label>Buscar <input name="q" value="{esc(p.get("q"))}"></label> ')
            if tipo in ("relatorios", "contratos", "concentracao", "orcamento", "indicadores", "mudancas"):
                partes.append(f'<label>Ano <input size="4" name="ano" value="{esc(p.get("ano"))}"></label> ')
            partes.append(f'<button>Buscar</button></form><p>{d["total"]} resultados · página {d["pagina"]}</p><ol class="lista">')
            for r in d["resultados"]:
                partes.append(f'<li><a href="{esc(qs({}, id=r["id"]))}">{esc(r["titulo"])}</a>'
                              f'<div class="meta">{esc(r["resumo"])}</div></li>')
            partes.append("</ol>")
            for n, t in ((d["pagina"]-1, "Anterior"), (d["pagina"]+1, "Próxima")):
                if n > 0 and (n-1)*d["limite"] < d["total"]:
                    partes.append(f'<a href="{esc(qs(p, pagina=n))}">{t}</a> ')
    api = "/api/pronto" + ("/"+tipo if tipo else "")
    partes.append(f'<p class="meta">Publicado em {esc(data_br(d["gerado_em"]))} · '
                  f'<a href="/atualizacoes/{d["execucao_id"]}">Coleta {d["execucao_id"]}</a> · '
                  f'<a href="{api}{esc(qs(p))}">JSON</a></p>')
    return pagina(titulo, "".join(partes), secao="/analises")


GUIA_RESUMOS = ('<nav aria-label="Consultas"><a href="/analises">Análises</a><a href="/fichas">Fichas de compras</a>'
                '<a href="/pagamentos">Pagamentos mensais</a><a href="/cobertura">Cobertura dos dados</a></nav>')


def tabela_resumo(registros, campos, titulo, *, filtros=None):
    def celula(r, k):
        v = r.get(k)
        if k == "ficha":
            return f'<a href="/ficha{esc(qs({}, id=r["licitacao_id"]))}">{esc(r["chave"] or r["licitacao_id"])}</a>'
        if k == "orgao" and "mes" in r and v:
            return f'<a href="{esc(qs(filtros or {}, ano=r["mes"][:4], orgao=v, pagina=None))}">{esc(v)}</a>'
        if k == "fornecedor" and v and "mes" not in r:
            cnpj = resumos.formatos_cnpj(r.get("fornecedor_documento"))
            if cnpj and r.get("ano"):
                url = qs({}, ano=r["ano"], q=cnpj[0], orgao=r.get("orgao"))
                return f'{esc(v)} · <a href="/pagamentos{esc(url)}">Pagamentos ao CNPJ em {esc(r["ano"])}</a>'
        if k == "id_registro" and v:
            return f'<a href="/registro/{esc(v)}">Registro {esc(v)}</a>'
        if v is None:
            return "—"
        if k in ("valor", "valor_global", "valor_acrescido", "valor_homologado", "pago", "empenhado",
                 "liquidado", "reforco", "anulado", "alta", "media", "diferenca", "diferenca_alta"):
            return reais(v)
        if k in ("data", "vigencia_inicio", "vigencia_fim", "ultima_data", "coleta"):
            return esc(data_br(v))
        if isinstance(v, list):
            return esc(", ".join(v)) or "—"
        return esc(v)
    cab = inicio_tabela(titulo, campos.values())
    corpo = "".join("<tr>" + "".join(f"<td>{celula(r, k)}</td>" for k in campos) + "</tr>" for r in registros)
    return f'{cab}{corpo}</tbody></table></div>'


def corpo_ficha(d):
    c, r = d["compra"], d["resumo"]
    partes = [f'<h1>{esc(c["chave"] or c["licitacao_id"])}</h1>',
              f'<p>{esc(c["objeto"] or "Compra citada no histórico do TCE")}</p>',
              f'<p class="meta">{esc(c["licitacao_id"])} · {esc(c["situacao"] or c["origem"])}</p>']
    if c["id_registro"]:
        partes.append(f'<a href="/registro/{c["id_registro"]}">Registro da compra</a>')
    if url_segura(c["link"]):
        partes.append(f' · <a href="{esc(c["link"])}">Consultar no PNCP</a>')
    if c["processo"] is not None:
        partes.append(f'<p>Processo {esc(c["processo"])}/{esc(c["processo_ano"])}</p>')
    partes.append(f'<h2>Pagamentos identificados · {reais(r["pago"]) or "sem valor disponível"}</h2>')
    partes.append(tabela_resumo([{**r, "valor_homologado": c["valor_homologado"]}],
                  dict(valor_homologado="Homologado", alta="Certeza alta", media="Certeza média",
                       diferenca="Pago menos homologado", diferenca_alta="Diferença só com certeza alta"),
                  "Pagamentos e valor homologado"))
    partes.append(f'<p>Exercícios detalhados do TCE · {esc(", ".join(map(str, d["anos_detalhados"])) or "nenhum")}</p>')
    if r["status"] == "acima":
        partes.append("<p><strong>O pagamento vinculado supera o homologado em mais de 1%.</strong> "
                      + {"dentro": "Com apenas os vínculos de alta certeza, fica dentro da tolerância.",
                         "sem_dado": "Não há pagamentos de alta certeza para repetir a comparação.",
                         "acima": "A diferença persiste com apenas os vínculos de alta certeza."}[r["status_alta"]]
                      + " Isso por si só não comprova irregularidade.</p>")
    partes.append(f'<p class="meta">{esc(d["metodo"])}</p>')
    if d["pagamentos"] or d["empenhos"]:
        partes.append('<p class="meta">Os links de pagamentos ao CNPJ abrangem todas as compras do fornecedor '
                      'no órgão e no ano indicados. A ficha reúne os vínculos desta compra.</p>')
    for a in d["alertas"]:
        partes.append(f'<p><strong>{esc(a["titulo"])}</strong> {esc(a["prova"])} {esc(a["nao_prova"])}</p>')
    vigencia = dict(vigencia_inicio="Início", vigencia_fim="Fim")
    for k, titulo, campos in [
            ("contratos", "Contratos", dict(numero="Contrato", controle_pncp="Controle", fornecedor="Fornecedor",
                                            valor_global="Global", **vigencia)),
            ("aditivos", "Aditivos", dict(controle_contrato="Contrato", numero_termo="Termo", tipo="Tipo",
                                         data="Assinatura", valor_acrescido="Acréscimo", vigencia_fim="Fim", objeto="Objeto")),
            ("atas", "Atas", dict(numero="Ata", ano="Ano", **vigencia, cancelada="Cancelada (1 = sim)")),
            ("empenhos", "Empenhos", dict(ano="Ano", orgao="Órgão", empenho="Número", fornecedor="Fornecedor",
                                         empenhado="Empenhado", reforco="Reforço", anulado="Anulado",
                                         liquidado="Liquidado", pago="Pago", metodo="Vínculo")),
            ("pagamentos", "Pagamentos", dict(data="Data", orgao="Órgão", empenho="Empenho", fornecedor="Fornecedor",
                                              valor="Pago", certeza="Certeza")),
            ("itens", "Itens", dict(numero_item="Item", descricao="Descrição", quantidade="Qtd.", unidade="Unidade",
                                    valor_homologado="Homologado", fornecedores="Vencedores", situacao="Situação")),
            ("documentos", "Possíveis menções no Diário", dict(data="Data", edicao="Edição", texto="Publicação"))]:
        if k != "empenhos":
            campos["id_registro"] = "Fonte"
        regs = d[k]
        partes.append(f'<details{" open" if 0 < len(regs) <= 6 else ""}><summary>{titulo} ({len(regs)})</summary>')
        partes.append(tabela_resumo(regs, campos, titulo) if regs else "<p>Nenhum registro vinculado nesta publicação.</p>")
        partes.append("</details>")
    return "".join(partes)


def html_resumo(rota, d, p):
    titulo = {"ficha": "Ficha da compra", "fichas": "Fichas de compras",
              "pagamentos": "Pagamentos mensais", "cobertura": "Cobertura dos dados"}[rota]
    partes = [GUIA_RESUMOS]
    if rota == "ficha":
        partes.append(corpo_ficha(d))
    else:
        partes.append(f'<h1>{titulo}</h1><form class="filtros">')
        dica = {"fichas": "Objeto, fornecedor ou controle", "pagamentos": "Fornecedor ou documento",
                "cobertura": "Cidade, fonte ou indicador"}[rota]
        partes.append(f'<label>{dica} <input name="q" value="{esc(p.get("q"))}"></label> ')
        if rota != "cobertura":
            partes.append(f'<label>Ano <input name="ano" size="4" value="{esc(p.get("ano") or d.get("ano"))}"></label> ')
        if rota == "pagamentos":
            partes.append(f'<label>Órgão <input name="orgao" value="{esc(p.get("orgao"))}"></label> ')
        if rota == "fichas":
            opcoes = (("", "Todas"), ("acima", "Acima do homologado"), ("dentro", "Dentro da tolerância"),
                      ("sem_dado", "Sem dados para comparar"))
            partes.append('<label>Comparação com o homologado<select name="status">' +
                          "".join(f'<option value="{k}"{" selected" if p.get("status") == k else ""}>{t}</option>'
                                  for k, t in opcoes) + '</select></label>')
        if rota == "cobertura":
            for campo, rot in (("ibge", "Código IBGE"), ("fonte", "Fonte"), ("origem", "Origem"),
                               ("indicador", "Indicador")):
                if p.get(campo):
                    partes.append(f'<label>{rot}<input name="{campo}" value="{esc(p[campo])}"></label>')
            partes.append('<label><input type="checkbox" name="ausentes" value="1"'
                          + (' checked' if p.get("ausentes") == "1" else '')
                          + '> Apenas indicadores previstos sem registros</label>')
        partes.append('<button>Buscar</button></form>')
        partes.append(f'<p class="meta">{esc(d["metodo"])}</p>')
        if rota == "fichas":
            partes.append(f'<p><a href="{esc(qs(p, status="acima", pagina=None))}">Acima do homologado</a> · '
                          '<a href="/fichas">Limpar filtros</a></p>')
            campos = dict(ficha="Compra", objeto="Objeto", valor_homologado="Homologado", pago="Pago",
                          contratos="Contratos", aditivos="Aditivos", atas="Atas")
        elif rota == "pagamentos":
            ano = d["ano"]
            partes.append(f'<h2>{ano or "Pagamentos"} · {reais(d["pago"]) or "sem dados"}</h2>')
            cobertura = d.get("cobertura_mensal", {})
            meses = cobertura.get("meses_com_registros", [])
            if meses:
                partes.append(f'<p>Último mês com pagamentos no recorte · <strong>{mes_br(meses[-1])}</strong>. '
                              'O total considera apenas os meses com registros.</p>')
            for campo, mensagem in (("meses_sem_registros_no_acervo", "Sem pagamentos registrados no acervo"),
                                    ("meses_sem_resultado_para_filtros", "Há pagamentos no acervo, mas nenhum corresponde aos filtros")):
                if cobertura.get(campo):
                    lista = ", ".join(mes_br(m) for m in cobertura[campo])
                    partes.append(f'<p class="sub">{mensagem} · {lista}.</p>')
            if cobertura.get("meses_sem_registros_no_acervo"):
                partes.append('<p class="meta">A falta de registros não comprova gasto zero. '
                              '<a href="/atualizacoes">Ver a última coleta e a competência do TCE</a>.</p>')
            if d["meses_comuns"]:
                var = f' ({d["variacao_pct"]:+.2f}%)'.replace(".", ",") if d["variacao_pct"] is not None else ""
                partes.append(f'<p>Meses em comum ({", ".join(d["meses_comuns"])}) · '
                              f'{ano-1} — {reais(d["anterior"])} · {ano} — {reais(d["comparavel"])}{var}</p>')
            partes.append(tabela_resumo([dict(r, pago=r["centavos"]/100) for r in d["serie"]
                                         if r["mes"].startswith(str(ano))],
                                        dict(mes="Mês", pago="Pago", ultima_data="Último pagamento"),
                                        f"Totais mensais de {ano}"))
            if d["areas_arquivo_anual"]:
                partes.append("<details><summary>Por área no arquivo anual do TCE</summary>"
                              "<p>Fonte separada, sujeita a revisões. Não some estes valores aos mensais.</p>"
                              + tabela_resumo(d["areas_arquivo_anual"], dict(funcao="Área", pago="Pago"),
                                              "Pagamentos por área no arquivo anual do TCE") + "</details>")
            campos = dict(mes="Mês", orgao="Órgão", fornecedor="Fornecedor", documento="Documento",
                          eventos="Pagamentos", pago="Pago", id_registro="Exemplo")
        else:
            partes.append(f'<p><a href="{esc(qs(p, ausentes=1, pagina=None))}">Indicadores previstos sem registros</a> · '
                          '<a href="/cobertura">Limpar filtros</a></p>')
            campos = dict(cidade="Cidade", origem="Origem", indicador="Indicador", unidade="Unidade", observacao="Situação",
                          primeira="De", ultima="Até", lacunas="Sem registro", coleta="Coleta", id_registro="Exemplo")
        partes.append(f'<p>{d["total"]} resultados · página {d["pagina"]}</p>')
        if d["registros"]:
            partes.append(tabela_resumo(d["registros"], campos, titulo, filtros=p))
        for n, texto in ((d["pagina"]-1, "Anterior"), (d["pagina"]+1, "Próxima")):
            if 0 < n and (n-1)*d["limite"] < d["total"]:
                partes.append(f'<a href="{esc(qs(p, pagina=n))}">{texto}</a> ')
    partes.append(f'<p class="meta">Publicado em {esc(data_br(d["gerado_em"]))} · '
                  f'<a href="/api/{rota}{esc(qs(p))}">JSON</a></p>')
    return pagina(titulo, "".join(partes))


def html_compras(d):
    ano = d["ano"]
    links = " · ".join(f'<a href="?ano={a}">{a}</a>' if a != ano else f"<b>{a}</b>" for a in d["anos"])
    partes = [GUIA_RESUMOS, f'<h1>Compras, contratos e aditivos · {esc(ano)}</h1><nav>{links}</nav>',
              f'<p class="sub">{esc(d["metodo"])}</p>']
    if d["serie"]:
        cres = sorted(d["serie"], key=lambda r: r["ano"])
        partes.append('<h2>Resumo por ano (PNCP e portal municipal)</h2>')
        partes.append('<div class="par">' + graficos.colunas(
            [r["ano"] for r in cres],
            [("Licitações no PNCP", [r["licitacoes"] for r in cres]),
             ("Licitações no portal da Prefeitura", [r["licitacoes_portal"] for r in cres])],
            legenda="Licitações publicadas por ano em cada origem", tabela=False, inteiro=True))
        com_pncp = [r for r in cres if r["licitacoes"] or r["contratos"]]
        partes.append(graficos.colunas(
            [r["ano"] for r in com_pncp],
            [("Homologado em licitações", [r["valor_homologado"] for r in com_pncp]),
             ("Contratado", [r["valor_contratado"] for r in com_pncp])],
            dinheiro=True, legenda="Valores no PNCP por ano. O PNCP só cobre o município a partir da adesão, "
                                   "então anos antigos baixos não indicam menos compras", tabela=False) + "</div>")
        partes.append(inicio_tabela("Compras por ano", ["Ano", "Licitações", "Homologado", "Contratos",
                                                       "Contratado", "Atas", "Aditivos", "Portal local"]))
        for r in d["serie"]:
            sem_c = f' <span class="meta">({r["contratos_sem_valor"]} sem valor)</span>' if r.get("contratos_sem_valor") else ""
            partes.append(f'<tr><th scope="row"><a href="?ano={r["ano"]}">{r["ano"]}</a></th><td class="n">{r["licitacoes"]}</td>'
                          f'<td class="n">{reais(r["valor_homologado"]) or "—"}</td><td class="n">{r["contratos"]}</td>'
                          f'<td class="n">{reais(r["valor_contratado"]) or "—"}{sem_c}</td><td class="n">{r["atas"]}</td>'
                          f'<td class="n">{r["aditivos"]}</td><td class="n">{r["licitacoes_portal"]}</td></tr>')
        partes.append('</tbody></table></div><p class="meta">Homologado soma só as licitações que já têm valor '
                      'homologado (as demais costumam estar em andamento, desertas ou fracassadas). “—” indica que '
                      'nenhuma tinha valor, não zero. Aditivos contam no ano do termo.</p>')
    if d["modalidades"]:
        partes.append(f'<h2>Modalidades em {esc(ano)}</h2>')
        partes.append(inicio_tabela(f"Modalidades em {ano}", ["Modalidade", "Processos", "Estimado", "Homologado"]))
        for m in d["modalidades"]:
            partes.append(f'<tr><th scope="row">{esc(m["modalidade"])}</th><td class="n">{m["licitacoes"]}</td>'
                          f'<td class="n">{reais(m["valor_estimado"]) or "—"}</td><td class="n">{reais(m["valor_homologado"]) or "—"}</td></tr>')
        partes.append('</tbody></table></div>')
    if d["fornecedores"]:
        partes.append(f'<h2>Maiores contratados em {esc(ano)} (PNCP × TCE-SP)</h2>')
        partes.append(inicio_tabela(f"Maiores contratados em {ano}", ["Fornecedor", "Documento", "Contratos",
                      "Contratado (PNCP)", "Aditivos", f"Pago pela Prefeitura em {ano} (TCE)"]))
        for f in d["fornecedores"]:
            doc_cell = esc(f["documento"])
            if f.get("cnpj_digitos"):
                filtros = qs({}, fonte="tce_despesas", evento="Valor Pago", ano=ano, orgao="Prefeitura",
                             cnpj=f["cnpj_digitos"])
                doc_cell = f'<a href="/busca{esc(filtros)}">{esc(f["documento"])}</a>'
            pago_txt = reais(f["pago_tce"]) if f["pago_tce"] is not None else "—"
            partes.append(f'<tr><th scope="row">{esc(f["fornecedor"])}</th><td>{doc_cell}</td><td class="n">{f["contratos"]}</td>'
                          f'<td class="n">{reais(f["valor_contratado"])}</td><td class="n">{f["aditivos"]}</td><td class="n">{pago_txt}</td></tr>')
        partes.append('</tbody></table></div><p class="meta">“Pago” soma todos os pagamentos da Prefeitura ao CNPJ '
                      'no ano, de qualquer contrato (inclusive de anos anteriores); não é o pago deste contrato. '
                      'Pagamentos da Câmara e da previdência ficam fora (campo pago_tce_outros_orgaos no JSON).</p>')
    cp = d["conciliacao_portal"]
    partes.append(f'<h2>Conciliação com o portal e Diário Oficial ({esc(ano)})</h2>'
                  f'<p>PNCP: {cp["pncp_licitacoes"]} licitações, {cp["pncp_contratos"]} contratos, {cp["pncp_atas"]} atas, {cp["pncp_aditivos"]} aditivos. '
                  f'Portal da Prefeitura: {cp["portal_licitacoes"]} licitações, {cp["diario_materias_licitacao"]} matérias no Diário Oficial. '
                  f'Processos vinculados por número/ano: <b>{cp["processos_vinculados"]}</b>.</p>')
    ir = d.get("itens_resumo")
    if ir:
        partes.append(f'<h2>Itens e preços unitários no PNCP ({esc(ano)})</h2>'
                      f'<p>Itens coletados: <b>{ir["total_itens"]}</b> · Homologados com fornecedor: <b>{ir["itens_homologados"]}</b> '
                      f'· Total homologado: <b>{reais(ir["valor_homologado_total"])}</b>.</p>'
                      + (f'<p class="alerta">{len(ir["compras_que_nao_fecham"])} compra(s) com soma dos itens diferente '
                         f'do homologado da licitação: '
                         + ", ".join(f'<a href="/registro/{x["licitacao_id"]}">{esc(x["compra"])}</a> '
                                     f'({reais(x["diferenca"])})' for x in ir["compras_que_nao_fecham"][:10]) + '.</p>'
                         if ir.get("compras_que_nao_fecham") else "")
                      + (f'<p class="meta">{ir["itens_com_resultado_indisponivel"]} item(ns) marcados com resultado no PNCP '
                         f'vieram sem o resultado; ficaram sem valor homologado.</p>'
                         if ir.get("itens_com_resultado_indisponivel") else ""))
    partes.append(f'<h2>Pontos para conferência ({len(d["alertas"])})</h2>'
                  '<p class="sub">Alerta indica divergência de cadastro ou prazo para conferir no processo; não prova irregularidade.</p>')
    if d["alertas"]:
        partes.append('<ol class="lista">')
        for a in d["alertas"]:
            v_txt = reais(a["valor"]) if a["valor"] is not None else ""
            tit = esc(a["titulo"])
            if a.get("registro_id"):
                tit = f'<a href="/registro/{a["registro_id"]}">{tit}</a>'
            partes.append(f'<li><span class="valor">{v_txt}</span><div class="linha1">{esc(a["controle"])}</div>'
                          f'{tit}<div class="meta">{esc(a["descricao"])}</div></li>')
        partes.append('</ol>')
    else:
        partes.append('<p>Nenhum alerta encontrado neste ano.</p>')
    partes.append(f'<p><a href="/api/compras?ano={esc(ano)}">Dados e alertas em JSON</a></p>')
    return pagina("Compras e contratos", "".join(partes))


def html_sobre(base):
    ex = [("/api/compras?ano=2025", "cruzamento de licitações, contratos, aditivos, TCE-SP e alertas"),
          ("/api/regiao?ano=2025", "comparação regional de serviços e gastos"),
          ("/api/servicos?ano=2025", "cargos, produção ambulatorial, matrículas, Ideb, esgoto e gastos"),
          ("/api/temas", "saúde, educação, saneamento, pessoal e repasses federais"),
          ("/api/painel?ano=2025", "população, PIB e execução mensal"),
          ("/api/fontes", "lista das coleções, quantos itens e quando foram atualizadas"),
          ("/api/registros?fonte=pncp_contratos&q=merenda", "busca por palavras (sem acento, todas precisam aparecer)"),
          ("/api/registros?fonte=tce_despesas&pessoa=NOME&desde=2026-01-01&ordem=-valor", "filtros por fornecedor, período e ordem"),
          ("/api/registros/1", "um item completo, com todas as versões que já teve"),
          ("/api/resumo?fonte=tce_despesas&evento=Valor+Pago&agrupar=pessoa&desde=2026-01-01", "quanto foi pago a cada fornecedor (também: orgao, mes, ano, evento, modalidade...). Em despesas, sempre escolha um evento"),
          ("/api/resumo?fonte=tce_despesas&evento=Valor+Pago&agrupar=orgao&desde=2026-01-01", "quanto cada órgão pagou (Prefeitura, Câmara, previdência)"),
          ("/api/saude", "situação de cada fonte: em dia, atrasada ou com falha"),
          ("/api/execucoes", "registro de coletas"),
          ("/api/auditoria/verificar", "recalcula e confere toda a cadeia de hashes"),
          ("/llms.txt", "instruções resumidas para agentes de IA")]
    lis = "".join(f"<li><a href='{esc(u)}'><code>{esc(u)}</code></a><div class='meta'>{esc(d)}</div></li>" for u, d in ex)
    corpo = f"""<h1>Sobre o acervo e a API</h1>
<p>Um script no servidor consulta as fontes oficiais várias vezes ao dia, limpa os dados (datas, valores, nomes,
documentos) e compara com o que já estava guardado. Nada é apagado: se um item muda ou some da origem, a versão antiga
continua aqui, e a mudança entra no <a href="/atualizacoes">registro de atualizações</a>.</p>
<p>O código é aberto e está em <a href="{REPO}">{REPO_CURTO}</a>: dá para ler como cada fonte é
baixada e limpa, conferir os cálculos dos painéis e ver no <a href="{REPO}/blob/main/TODO.md">checklist de dados</a>
o que ainda falta. Só usa a biblioteca padrão do Python 3.</p>
<h2>Fontes</h2><ul>{"".join(f"<li><b>{esc(f.nome)}</b>: {esc(f.publicador)}. {esc(f.descricao)}</li>" for f in FONTES.values())}</ul>
<h2>Imagens</h2><ul>{"".join(f'<li><a href="{u}">{esc(n)}</a>: {esc(c)}.</li>' for n, c, u in IMAGENS)}</ul>
<h2>Privacidade</h2><p>Pessoas físicas aparecem só com o código do TCE ou com o CPF mascarado (***.123.456-**), como no
Portal da Transparência federal. O mascaramento vale também para CPF escrito dentro do nome do fornecedor ou do objeto,
em todas as páginas, na API e no CSV. Não é possível buscar por CPF completo.</p>
<h2>API para programas e agentes de IA</h2>
<p>Tudo é JSON, sem chave de acesso, só leitura. Endereço base: <code>{esc(base)}</code>.
Parâmetros de <code>/api/registros</code>: <code>fonte, q, orgao, pessoa, cnpj (fornecedor), ano (AAAA), desde, ate</code> (AAAA-MM-DD),
<code>valor_min, valor_max, escopo, removidos</code> (0 padrão, 1 ou todos), <code>ordem</code> (data, -data, valor, -valor, alterado),
<code>limite</code> (até {LIMITE_MAX}), <code>pagina</code>, <code>formato=csv</code>. Sem <code>fonte</code>, a lista traz só Taquarituba. As coleções das cidades vizinhas só vêm quando pedidas pelo nome.</p><ol class="lista">{lis}</ol>
<h2>Como conferir a auditoria</h2>
<p>Cada versão de um item é guardada pelo SHA-256 do seu JSON canônico (chaves ordenadas, UTF-8, sem espaços).
Cada coleta tem um selo SHA-256 que cobre seus números, a lista de eventos, os hashes dos arquivos brutos e o selo da
coleta anterior. Mudar qualquer coisa no passado quebra a cadeia, e <a href="/api/auditoria/verificar">/api/auditoria/verificar</a> aponta onde.
A verificação também reconstrói o estado atual de cada item a partir dos eventos selados e confere se o valor, a data, o
órgão e o fornecedor exibidos são os da versão guardada.</p>
<p>Limite: quem controla o servidor poderia apagar as últimas coletas inteiras e deixar uma cadeia menor, mas íntegra.
Para pegar isso, guarde de tempos em tempos o selo atual de <a href="/api/auditoria/selo">/api/auditoria/selo</a>
fora daqui (num e-mail, num repositório, no arquivo da internet) e compare depois.</p>"""
    return pagina("Sobre e API", corpo)


def llms_txt(base):
    fontes = "\n".join(f"- {f.id}: {f.nome}. {f.descricao} Origem: {f.publicador}." for f in FONTES.values())
    paginas = "\n".join(f"- {u} = {api} : {nome}. {desc}" for u, api, nome, desc in GUIA)
    return f"""# Acervo de Transparência de Taquarituba/SP

> API JSON somente leitura, sem autenticação, com dados públicos do município de Taquarituba/SP (IBGE 3553807):
> orçamento e execução, compras e contratos, pessoal, saúde, educação, saneamento, proteção social, atos oficiais
> e comparação com Itaí, Fartura e Taguaí. Coletados de fontes oficiais por script, com histórico auditável.

Base: {base}
Código-fonte (coletores, limpeza e cálculos dos painéis): {REPO}
Lacunas conhecidas e cobertura por cidade: {REPO}/blob/main/TODO.md

## Receitas rápidas (uma ou duas chamadas)
- Comece por /api/pronto. GET /api/pronto/{{tipo}}?completo=1 retorna dados calculados, com método e publicação. Use id= para abrir a ficha. Para volume, /dados/analises.zip (CSV e JSONL) ou /dados/analises.sqlite. Pagamentos candidatos de contratos não são confirmados e não devem ser somados.
- Compras: /api/fichas?ano=2025 e /api/ficha?id=<licitacao_id>. Conferir certeza dos vínculos e anos_detalhados.
- Pagamentos mensais: /api/pagamentos?ano=2026 (q=fornecedor ou documento, orgao=nome exato). Não somar com o TCE anual.
- Períodos observados: /api/cobertura?ibge=3553807 (fonte, origem, indicador). Lacunas não significam zero.
- Quanto se gastou com uma área: GET /api/gastos?ano=2025&subfuncao=12.306 (merenda). Também funcao=12 (educação), funcao=10 (saúde), acao=, programa=, elemento=3390, fonte_recurso=, fornecedor=<CNPJ>, orgao=. Devolve pago, empenhado_liquido, liquidado, divisão por fornecedor, licitação, fonte de recurso, ação, elemento e mês, conferência com a DCA e, na merenda, o repasse do PNAE.
- Qualquer outra pergunta sobre gastos, licitações, contratos e Diário: GET /api/sql?q=SELECT ... (só leitura, até 5000 linhas e 10 s). Tabelas e exemplos em GET /api/dados. Em despesa_evento filtre sempre um evento: evento='Valor Pago' é o desembolso; Empenhado, Reforço, Anulação e Valor Liquidado são etapas do mesmo gasto e não se somam.
- Exemplo: "quanto se gastou com merenda em 2025" = SELECT ROUND(SUM(valor),2) FROM despesa_evento WHERE ano=2025 AND evento='Valor Pago' AND subfuncao_codigo='12.306' (resultado esperado em 2025: 9977201.68, igual à linha "Demais Subfunções" da função 12 na DCA).
- De qual licitação veio um pagamento: despesa_evento.licitacao_id → licitacao (chave ano|modalidade|número, objeto, homologado, link do PNCP). A tabela ligacao diz como cada ligação foi feita e a certeza.
- Conferências entre fontes (TCE x DCA, merenda x PNAE, pago x homologado): GET /api/conciliacoes?ano=2025. Alertas com regra, prova e o que não provam: GET /api/alertas?ano=2025.
- Banco inteiro para análise local: /dados/acervo-publico.sqlite (ou .gz). Abre com sqlite3, DuckDB ou Datasette.

## Por onde começar
1. GET /api/fontes para ver quais coleções têm dados (itens > 0), o período coberto e a última coleta. Coleção com 0 itens ainda não foi coletada neste servidor (ultima_coleta nulo) ou veio vazia da origem.
2. Para uma pergunta ampla, use o painel pronto mais próximo (lista abaixo). Para um item específico, use /api/registros com filtros.
3. Confira o campo metodo dos painéis antes de comparar ou somar. null e ausência significam dado indisponível, nunca zero.

## Páginas e a API equivalente
{paginas}
- /fonte/{{id}} = /api/registros?fonte={{id}} : uma coleção
- /registro/{{n}} = /api/registros/{{n}} : um item, com link de origem e todas as versões

## Fontes (parâmetro fonte)
{fontes}

## Endpoints
- GET /api : índice da API e parâmetros
- GET /api/fontes : coleções, total de itens, período coberto e data da última coleta
- GET /api/registros : lista paginada. Parâmetros: fonte, q (palavras, sem acento), orgao, pessoa, cnpj (fornecedor), ano (AAAA), desde, ate (AAAA-MM-DD), valor_min, valor_max, escopo, evento, removidos (0|1|todos), ordem (data|-data|valor|-valor|alterado), limite (máx {LIMITE_MAX}), pagina, formato=csv. Sem fonte, traz só Taquarituba: as coleções das cidades vizinhas (regiao, itai_diario, itai_licitacoes) só vêm quando pedidas pelo nome em fonte
- GET /api/registros/{{id}} : item completo e histórico de versões
- Formato de /api/registros: {{"total", "soma_valor", "soma_aviso", "valores_ausentes", "soma_parcial", "pagina", "limite", "paginas", "registros": [{{"id", "fonte", "chave", "escopo", "removido_na_origem", "dados": {{"data", "valor", "orgao", "pessoa", "titulo", "link", ...campos da fonte}}}}]}}. Os campos comuns ficam dentro de dados.
- Números de processo: q=83/2021 também acha 083/2021 e 83/21. O Diário Oficial (prefeitura_diario) guarda o resumo de cada matéria publicado pela Prefeitura, não o PDF inteiro: número que só aparece no PDF não é achado.
- GET /api/regiao?ano=2025 : Taquarituba, Itaí, Fartura e Taguaí. Compare apenas valores disponíveis no mesmo ano e meses_sus_referencia. A fonte regiao contém somente municípios vizinhos. Para dados locais, filtre a fonte municipal desejada.
- GET /api/compras?ano=2025 : cruzamento PNCP (licitações, contratos, atas, aditivos) x TCE-SP (Valor Pago por CNPJ) x portal municipal, com alertas objetivos de conferência (Lei 14.133/2021).
- GET /api/servicos?ano=2025 : serie anual com gastos, matrículas, Ideb, consultas, quadro de pessoal e SINISA. ano seleciona detalhes de escola, folhas e sus. Padrão última DCA. Leia metodo. Use medida e unidade nos registros, sem somar totais com cargos. Procedimentos não representam pacientes únicos.
- GET /api/temas?ano=2025 : cinco áreas, variação, valores por habitante, conferência com o TCE e último Censo de esgoto. Sem ano usa a última DCA. Leia metodo, base e esgotamento.ano. Em tesouro_dca e ibge_esgoto use medida e unidade, sem somar subtotais. contas contém IDs para /api/registros/{{id}}.
- GET /api/painel?ano=2025 : população, PIB nominal em BRL, receitas, repasses_correntes (total, FPM, SUS, FNDE) e pagamentos mensais. Sem ano usa o último disponível. Totais só para meses_comuns. null significa indisponível. Confira metodo.
- Em ibge_cidade use dados.medida e dados.unidade. Janeiro indica o ano de referência. valor fica nulo para não somar indicadores com transações.
- GET /api/resumo : totais agrupados (até {LIMITE_MAX} grupos; total_grupos e truncado avisam quando há mais). agrupar = orgao | pessoa | mes | ano | escopo | qualquer campo dos dados (ex.: evento, modalidade, situacao). Aceita os mesmos filtros de /api/registros. total vem null (com aviso) quando a soma misturaria coisas diferentes: em tce_despesas passe evento=Valor+Pago (ou agrupe por evento); sem fonte não há soma. itens_sem_valor não entram no total
- Em /api/registros, soma_valor segue a mesma regra (null com soma_aviso). valores_ausentes conta itens sem valor, que ficam fora da soma; soma_parcial=true quando há ausentes
- GET /api/saude : situação de cada fonte (última coleta boa, atraso, motivo de falha)
- GET /api/execucoes e /api/execucoes/{{id}} : registro de coletas e eventos
- GET /api/auditoria/verificar : confere a cadeia de hashes e se o estado atual de cada item é o que os eventos selados produzem (resultado guardado por até 10 min)
- GET /api/auditoria/selo : último selo da cadeia, para guardar fora do servidor e comparar depois

## Como usar bem
- Campos comuns em todo item (dentro de dados em /api/registros): data, valor (reais, float), orgao, pessoa (fornecedor), titulo, link (página na origem).
- pncp_atas não traz vencedor nem valor (o PNCP não os põe na ata): os vencedores estão em pncp_itens e na tabela ata do banco público (fornecedores_itens).
- Em tce_despesas, o mesmo empenho aparece em vários eventos (Empenhado, Valor Liquidado, Valor Pago, Anulação, Reforço). Para saber quanto foi pago, filtre evento=Valor+Pago ou agrupe por evento; não some todos os eventos juntos.
- Em tce_receitas, valores negativos são deduções (por exemplo, a parte do ICMS e do FPM que vai para o FUNDEB).
- Itens com removido_na_origem=true sumiram da fonte; são mantidos como histórico.
- Antes de publicar um número, confira no link de origem do item e cite a fonte e a data da coleta. /api/registros/{id} traz o campo citacao pronto.
- CPF aparece sempre mascarado (***.456.789-**), inclusive dentro de nomes; busca por CPF completo é recusada.
- Parâmetros inválidos (valor_min=abc, desde=05/2026) dão erro 400 com a explicação: o filtro nunca é ignorado em silêncio.
"""


def api_indice(base):
    return {"nome": TITULO, "base": base, "autenticacao": "nenhuma (somente leitura)",
            "documentacao": base + "/sobre", "para_agentes": base + "/llms.txt",
            "codigo_fonte": REPO, "lacunas_conhecidas": REPO + "/blob/main/TODO.md",
            "paginas": {u: {"nome": nome, "responde": desc, "api": api} for u, api, nome, desc in GUIA},
            "endpoints": {
                "/api/compras": "cruzamento PNCP x TCE-SP x portal municipal, alertas por ano=AAAA",
                "/api/regiao": "comparação regional por ano",
                "/api/servicos": "indicadores de serviço e gastos, detalhes por ano=AAAA",
                "/api/temas": "contas anuais e saneamento, ano=AAAA opcional",
                "/api/painel": "indicadores anuais e mensais, ano=AAAA opcional",
                "/api/fontes": "coleções disponíveis e situação",
                "/api/registros": "lista filtrável. Parâmetros: fonte, q, orgao, pessoa, cnpj (fornecedor), ano (AAAA), desde, ate, valor_min, valor_max, "
                                  "escopo, evento, removidos (0|1|todos), ordem (data|-data|valor|-valor|alterado), limite, pagina, formato=csv",
                "/api/registros/{id}": "item completo com histórico",
                "/api/resumo": "totais agrupados: agrupar=orgao|pessoa|mes|ano|escopo|<campo dos dados>, com os mesmos filtros. "
                               "Em tce_despesas exige evento (ou agrupar=evento) para haver total",
                "/api/saude": "situação de cada fonte: última coleta, última coleta boa, atraso e motivo de falha",
                "/api/execucoes": "registro de coletas (parâmetros: fonte, limite, pagina)",
                "/api/execucoes/{id}": "uma coleta e seus eventos (parâmetros: tipo, limite, pagina)",
                "/api/auditoria/verificar": "recalcula a cadeia de hashes e confere o estado atual contra os eventos",
                "/api/auditoria/selo": "último selo da cadeia, para guardar fora do servidor",
                "/api/pronto": "catálogo de análises, datas, métodos, ZIP e SQLite",
                "/api/pronto/{tipo}": "q, ano quando aplicável, pagina, limite (até 50), completo=1 ou id para a ficha",
                "/api/fichas": "compras por ano, q, status (acima, dentro, sem_dado), pagina, limite",
                "/api/ficha": "id=licitacao_id traz vínculos, itens, contratos, aditivos, atas, empenhos e pagamentos",
                "/api/pagamentos": "pagamentos mensais por ano, orgao, q (fornecedor ou documento), pagina, limite",
                "/api/cobertura": "períodos e lacunas por ibge, fonte, origem, indicador, q, pagina, limite",
                "/api/gastos": "gasto por área num ano: ano, subfuncao (12.306), funcao, programa, acao, elemento, "
                               "fonte_recurso, fornecedor, orgao; com divisão por fornecedor, licitação e fonte e "
                               "conferência com a DCA",
                "/api/sql": "consulta SQL só de leitura no banco público (q=SELECT ...)",
                "/api/dados": "dicionário das tabelas do banco público, exemplos de SQL e links de download",
                "/api/conciliacoes": "conferências entre fontes (tipo, ano, status, chave)",
                "/api/alertas": "alertas com regra, prova e o que não provam (tipo, ano)",
                "/dados/acervo-publico.sqlite": "banco público inteiro (também .gz)"},
            "fontes": list(FONTES)}


# ---------------------------------------------------------------- banco público (/dados)

def tabela_publica(con, tabela, p, filtros):
    w, a = [], []
    for campo in filtros:
        v = p.get(campo)
        if v:
            w.append(f"{campo} = ?"); a.append(int(v) if campo == "ano" and v.isdigit() else v)
    where = ("WHERE " + " AND ".join(w)) if w else ""
    limite = inteiro(p.get("limite"), 100, 1, LIMITE_MAX)
    pag = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
    total = con.execute(f"SELECT COUNT(*) FROM {tabela} {where}", a).fetchone()[0]
    linhas = con.execute(f"SELECT * FROM {tabela} {where} ORDER BY ano DESC, rowid LIMIT ? OFFSET ?",
                         [*a, limite, (pag - 1) * limite])
    return {"tabela": tabela, "descricao": publico.TABELAS[tabela][0], "filtros": {k: p[k] for k in filtros if p.get(k)},
            "total": total, "pagina": pag, "limite": limite, "registros": [dict(r) for r in linhas]}


def _link_sql(q):
    return "/dados?q=" + urllib.parse.quote(q)


def html_dados(con, p, resultado=None, erro=None):
    proprio = con is None
    if proprio:
        con = consultas.abrir()
    try:
        m = consultas.meta(con)
        dic = consultas.dicionario(con)
        anos = m.get("anos_despesa_detalhada") or []
        ano = anos[-1] if anos else None
        conc = con.execute("SELECT tipo, chave, descricao, valor_a, valor_b, diferenca, status FROM conciliacao "
                           "WHERE ano = ? AND tipo != 'pago_x_homologado' ORDER BY tipo, chave", (ano,)).fetchall()
        alerts = con.execute("SELECT tipo, ano, titulo, valor, prova, nao_prova FROM alerta "
                             "ORDER BY ano DESC, coalesce(valor, 0) DESC LIMIT 40").fetchall()
        n_alertas = con.execute("SELECT COUNT(*) FROM alerta").fetchone()[0]
    finally:
        if proprio:
            con.close()
    q = p.get("q", "")
    dl = dic["download"]
    downloads = []
    for campo, sufixo, descricao in (("sqlite_gz", "gz", "Acervo compactado"),
                                     ("sqlite", "sqlite", "Acervo para consultas SQL"),
                                     ("analises_zip", "zip", "Tabelas e séries em CSV e JSONL"),
                                     ("analises_sqlite", "analises", "Banco de análises")):
        if campo not in dl:
            continue
        url = dl[campo]
        tamanho = dl.get("bytes_" + sufixo)
        tam = f" · {tamanho / 1e6:.1f} MB".replace(".", ",") if tamanho else ""
        assinatura = dl.get("sha256_" + sufixo)
        prova = f" · SHA-256 <code>{esc(assinatura)}</code>" if assinatura else ""
        downloads.append(f'<li>{descricao} · <a href="{esc(url)}">{esc(url.split("/")[-1])}</a>{tam}{prova}</li>')
    partes = [
        "<h1>Dados abertos e SQL</h1>", GUIA_RESUMOS,
        "<p>Um banco SQLite com as tabelas do acervo já limpas e ligadas: cada evento de despesa do TCE-SP com "
        "função, subfunção, ação, elemento, fonte de recurso e histórico; empenhos com os totais de cada etapa; "
        "licitações do PNCP e as citadas nos históricos; contratos, atas, aditivos e itens; matérias do Diário "
        "Oficial com números de processo normalizados; contas anuais (DCA); repasses do FNDE. "
        "Mais as conferências automáticas entre fontes e os alertas, cada um com a regra que o gerou.</p>",
        f"<p class='meta'>Gerado em {esc(data_br(m.get('gerado_em', '')))} a partir da coleta "
        f"<a href='/atualizacoes/{esc(m.get('execucao_id'))}'>#{esc(m.get('execucao_id'))}</a> (selo "
        f"<code>{esc((m.get('selo_execucao') or '')[:16])}</code>). Despesa detalhada: "
        f"{esc(', '.join(str(a) for a in anos) or 'ainda não coletada')}. CPF sempre mascarado.</p>",
        "<h2>Baixar</h2>",
        f'<p class="alerta">{esc(dl["aviso"])}</p>' if dl.get("aviso") else "",
        "<ul>" + "".join(downloads) + "</ul>",
        "<p class='meta'>Abre com sqlite3, DuckDB (<code>ATTACH 'acervo-publico.sqlite'</code>) ou Datasette. "
        "O dicionário completo está em <a href='/api/dados'>/api/dados</a>.</p>",
        "<h2>Perguntas prontas</h2><ul>"
        + (f"<li><a href='/api/gastos?ano={ano}&amp;subfuncao=12.306'>Merenda (12.306) em {ano}</a>: total pago, "
           "por fornecedor, por licitação, por fonte de recurso, conferência com a DCA e repasse do PNAE</li>"
           f"<li><a href='/api/gastos?ano={ano}&amp;funcao=10'>Saúde em {ano}</a> · "
           f"<a href='/api/gastos?ano={ano}&amp;funcao=12'>Educação em {ano}</a></li>" if ano else "")
        + "".join(f"<li><a href='{esc(_link_sql(s))}'>{esc(perg)}</a></li>" for perg, s in consultas.EXEMPLOS)
        + "</ul>",
        "<h2>Consultar com SQL</h2>"
        f"<p class='meta'>Só SELECT, até {consultas.SQL_MAX_LINHAS} linhas e {consultas.SQL_MAX_S} s por consulta. "
        "Em despesa_evento, filtre sempre um evento (as etapas não se somam): <code>evento='Valor Pago'</code> "
        "para o desembolso.</p>"
        "<form method='get' action='/dados'><label for='consulta-sql'>Consulta SQL</label>"
        "<textarea id='consulta-sql' name='q' rows='6' style='width:100%;font-family:monospace'>"
        f"{esc(q)}</textarea><p><button type='submit'>Consultar</button></p></form>",
    ]
    if erro:
        partes.append(f"<p class='erro'>{esc(erro)}</p>")
    if resultado:
        cab = inicio_tabela("Resultado da consulta SQL", resultado["colunas"])
        corpo = "".join("<tr>" + "".join(f"<td>{esc(v)}</td>" for v in linha) + "</tr>"
                        for linha in resultado["linhas"][:500])
        partes.append(f"<p class='meta'>{len(resultado['linhas'])} linhas em {resultado['segundos']} s"
                      + (" (cortado no limite)" if resultado["truncado"] else "")
                      + (" · mostrando 500" if len(resultado["linhas"]) > 500 else "")
                      + f" · <a href='/api/sql?q={esc(urllib.parse.quote(q))}'>mesmo resultado em JSON</a></p>"
                      f"{cab}{corpo}</tbody></table></div>")
    if conc:
        linhas = "".join(f"<tr><th scope='row'>{esc(c['descricao'])}</th><td>{reais(c['valor_a'])}</td><td>{reais(c['valor_b'])}</td>"
                         f"<td>{reais(c['diferenca'])}</td><td>{esc(c['status'])}</td></tr>" for c in conc)
        partes.append(f"<h2>Conferências de {ano}</h2><p class='meta'>TCE-SP contra as contas anuais (DCA) por função "
                      "e subfunção, sem as despesas intraorçamentárias, e a merenda ao lado do repasse do PNAE. Todas "
                      "as conferências em <a href='/api/conciliacoes'>/api/conciliacoes</a>.</p>"
                      + inicio_tabela(f"Conferências de {ano}", ["O que se compara", "Primeira fonte",
                                      "Segunda fonte", "Diferença", "Situação"])
                      + f"{linhas}</tbody></table></div>")
    if alerts:
        itens = "".join(f"<li><strong>{esc(a['titulo'])}</strong>"
                        + (f" · {reais(a['valor'])}" if a["valor"] is not None else "")
                        + f"<br><span class='meta'>Mostra: {esc(a['prova'])}. Não mostra: {esc(a['nao_prova'])}.</span></li>"
                        for a in alerts)
        partes.append(f"<h2>Alertas</h2><p class='meta'>{n_alertas} alertas, gerados por regras explícitas. Alerta "
                      "não é acusação: cada um diz o que prova e o que não prova. Todos em "
                      f"<a href='/api/alertas'>/api/alertas</a>.</p><ul>{itens}</ul>")
    partes.append("<h2>Tabelas</h2>" + "".join(
        f"<details><summary><code>{esc(n)}</code> · {esc(t['descricao'])}</summary>"
        + inicio_tabela(f"Dicionário de {n}", ["Coluna", "Descrição"])
        + "".join(f"<tr><th scope='row'><code>{esc(c)}</code></th><td>{esc(d)}</td></tr>" for c, d in t["colunas"].items())
        + "</tbody></table></div></details>" for n, t in dic["tabelas"].items()))
    return pagina("Dados abertos e SQL", "".join(partes))


# ---------------------------------------------------------------- HTTP

def intervalo_download(faixa, tamanho):
    """Uma única faixa de bytes, com fim exclusivo. Pedidos múltiplos recebem o arquivo inteiro."""
    m = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", faixa.strip(), re.I)
    if not m or not any(m.groups()):
        return None
    if not m[1]:
        return max(0, tamanho - int(m[2])), tamanho
    inicio = int(m[1])
    fim = min(tamanho, int(m[2]) + 1) if m[2] else tamanho
    return inicio, fim


VAGAS = threading.BoundedSemaphore(PEDIDOS_SIMULTANEOS)
VAGAS_DOWNLOAD = threading.BoundedSemaphore(2)
DOWNLOADS_PUBLICOS = {"/dados/" + publico.NOME_ARQUIVO, "/dados/" + publico.NOME_ARQUIVO + ".gz",
                       "/dados/" + prontos.BANCO, "/dados/" + prontos.PACOTE}
ROTAS_RESUMOS = {"/fichas", "/ficha", "/pagamentos", "/cobertura"}
ROTAS_PUBLICO = ROTAS_RESUMOS | {"/api" + r for r in ROTAS_RESUMOS} | {"/dados", "/api/dados", "/api/gastos", "/api/sql", "/api/conciliacoes", "/api/alertas"}
_AUDITORIA = {"chave": None, "quando": 0.0, "resultado": None}
_AUDITORIA_TRAVA = threading.Lock()
# O site não usa JavaScript: a política proíbe script de qualquer origem e só permite os recursos do próprio site.
CSP = ("default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'none'")


def auditoria(con):
    """Verificação completa da cadeia, guardada por AUDITORIA_CACHE_S e refeita na hora se entrou coleta nova.
    Uma por vez, sem fila: enquanto uma roda, os outros pedidos recebem na hora o último resultado (com
    "em_andamento": true) ou None se ainda não há nenhum. Assim pedidos repetidos não ocupam as vagas do site."""
    if not _AUDITORIA_TRAVA.acquire(blocking=False):
        if _AUDITORIA.get("resultado") is None:
            return None
        return {**_auditoria_pronta(), "em_andamento": True}
    try:
        chave = tuple(con.execute("SELECT COUNT(*), MAX(id), (SELECT hash FROM execucoes ORDER BY id DESC LIMIT 1) "
                                  "FROM execucoes").fetchone())
        agora_s = time.time()
        if _AUDITORIA["chave"] != chave or agora_s - _AUDITORIA["quando"] > AUDITORIA_CACHE_S:
            _AUDITORIA.update(chave=chave, quando=agora_s, resultado=banco.verificar_cadeia(con))
        return _auditoria_pronta()
    finally:
        _AUDITORIA_TRAVA.release()


def _auditoria_pronta():
    r, quando = _AUDITORIA["resultado"], _AUDITORIA["quando"]
    return {**r, "verificado_em": dt.datetime.fromtimestamp(quando).astimezone().isoformat(timespec="seconds"),
            "reaproveitado_ate": dt.datetime.fromtimestamp(quando + AUDITORIA_CACHE_S).astimezone().isoformat(timespec="seconds")}


def selo_atual(con, base):
    e = con.execute("SELECT id, fonte, inicio, status, hash FROM execucoes ORDER BY id DESC LIMIT 1").fetchone()
    return {"execucao": dict(e) if e else None,
            "como_usar": "Guarde este selo fora do servidor (data, número da execução e hash). Depois confira que a "
                         "execução continua lá com o mesmo hash e que " + base + "/api/auditoria/verificar responde ok. "
                         "Se a execução sumiu ou mudou, o histórico foi reescrito."}


PREFIXO = "/transparencia"
SITE_DIR = Path(os.environ.get("PSOL_SITE_DIR", Path(__file__).resolve().parents[2] / "site-psol-taquarituba" / "public"))
SITE_ARQUIVOS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/assets/psol.png": ("assets/psol.png", "image/png"),
    "/favicon.ico": ("assets/psol.png", "image/png"),
    "/assets/vista.jpg": ("assets/vista.jpg", "image/jpeg"),
    "/assets/BarlowCondensed-Black.ttf": ("assets/BarlowCondensed-Black.ttf", "font/ttf"),
    "/assets/Barlow-OFL.txt": ("assets/Barlow-OFL.txt", "text/plain; charset=utf-8"),
}
DOMINIO = "psoltaquarituba.com.br"
LINK_LOCAL = re.compile(r"""(\s(?:href|src|action)=["'])/(?!/|transparencia(?:/|["'?#]))""")


class Manipulador(BaseHTTPRequestHandler):
    prefixo = ""
    server_version = "AcervoTransparencia/1.0"
    timeout = 60            # conexão parada (leitura lenta do pedido) não segura uma thread para sempre

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def base(self):
        # Atrás do Cloudflare Tunnel o pedido chega em http, mas o visitante usou https.
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        if proto not in ("http", "https"):
            proto = "http"
        return f"{proto}://{self.headers.get('Host', 'localhost')}{self.prefixo}"

    def enviar(self, status, corpo, tipo="text/html; charset=utf-8", extra=None, mascarado=False):
        # Inclui o HTML pré-calculado, compartilhado pelos dois domínios.
        if self.prefixo and tipo.startswith("text/html"):
            corpo = LINK_LOCAL.sub(r"\g<1>/transparencia/", corpo)
            if getattr(self, "institucional", False):
                corpo = corpo.replace('</nav></header>', '<a href="/">PSOL Taquarituba ↗</a></nav></header>', 1)
        if isinstance(corpo, str) and not mascarado:
            corpo = mascarar_texto(corpo)      # última barreira: nenhum CPF completo sai do site
        dados = corpo.encode("utf-8") if isinstance(corpo, str) else corpo
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if tipo.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP + "; font-src 'self'")
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(dados)

    def json(self, obj, status=200, *, extra=None):
        # Mascara campo a campo (e não o texto do JSON) para não tocar em números.
        self.enviar(status, json.dumps(mascarar_obj(obj), ensure_ascii=False, indent=1),
                    "application/json; charset=utf-8", extra=extra, mascarado=True)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        caminho = url.path.rstrip("/") or "/"
        host = self.headers.get("Host", "").partition(":")[0].lower().rstrip(".")
        self.institucional = institucional = host in (DOMINIO, "www." + DOMINIO) or getattr(self.server, "previa_psol", False)
        self.prefixo = ""
        if institucional and caminho in SITE_ARQUIVOS:
            arquivo, tipo = SITE_ARQUIVOS[caminho]
            try:
                conteudo = (SITE_DIR / arquivo).read_bytes()
            except OSError:
                return self.enviar(503, "Site temporariamente indisponível", "text/plain; charset=utf-8")
            return self.enviar(200, conteudo, tipo)
        if caminho == PREFIXO or caminho.startswith(PREFIXO + "/"):
            self.prefixo = PREFIXO
            caminho = caminho[len(PREFIXO):] or "/"
        elif institucional:
            # Catálogos já gerados podem conter URLs de API e downloads na raiz.
            if caminho.startswith(("/api/", "/dados/")) or caminho == "/api":
                destino = PREFIXO + url.path + ("?" + url.query if url.query else "")
                return self.enviar(307, b"", extra={"Location": destino})
            if caminho == "/robots.txt":
                return self.enviar(200, robots_txt(self.base() + PREFIXO), "text/plain; charset=utf-8")
            return self.enviar(404, '<a href="/">Voltar ao PSOL Taquarituba</a>')
        p = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        api = caminho.startswith("/api")
        if caminho in DOWNLOADS_PUBLICOS:
            return self.baixar_publico(caminho)
        if not VAGAS.acquire(timeout=ESPERA_VAGA_S):
            msg = "servidor ocupado; tente de novo em instantes"
            return (self.json({"erro": msg}, 503) if api
                    else self.enviar(503, pagina("Ocupado", f"<h1>Servidor ocupado</h1><p>{msg}.</p>")))
        con = None
        try:
            if self.servir_pronto(caminho, p):
                return
            con = banco.conectar(somente_leitura=True)
            if caminho != "/api/auditoria/verificar":
                limite = time.monotonic() + CONSULTA_MAX_S
                con.set_progress_handler(lambda: time.monotonic() > limite, 20000)
            self.rotear(con, caminho, p)
        except ValueError as e:
            self.json({"erro": str(e)}, 400) if api else self.enviar(400, pagina("Erro", f"<h1>Pedido inválido</h1><p>{esc(e)}</p>"))
        except (consultas.SemBancoPublico, consultas.Ocupado) as e:
            self.json({"erro": str(e)}, 503) if api else self.enviar(503, pagina("Indisponível", f"<h1>Indisponível</h1><p>{esc(e)}.</p>"))
        except sqlite3.OperationalError as e:
            if "interrupt" not in str(e):
                raise
            msg = f"a consulta passou de {CONSULTA_MAX_S} s e foi interrompida; use filtros mais específicos"
            self.json({"erro": msg}, 503) if api else self.enviar(503, pagina("Erro", f"<h1>Consulta longa demais</h1><p>{msg}.</p>"))
        except Exception as e:  # noqa: BLE001
            print("ERRO", caminho, repr(e), flush=True)
            self.json({"erro": "erro interno"}, 500) if api else self.enviar(500, pagina("Erro", "<h1>Erro interno</h1>"))
        finally:
            if con is not None:
                con.close()
            VAGAS.release()

    def baixar_publico(self, caminho):
        """Reserva uma vaga apenas para transferências com corpo. HEAD só lê os metadados."""
        arq = publico.pasta() / caminho.rsplit("/", 1)[1]
        vagas = VAGAS_DOWNLOAD if self.command != "HEAD" else None
        if vagas is not None and not vagas.acquire(blocking=False):
            return self.json({"erro": "muitos downloads ao mesmo tempo; tente de novo em instantes"},
                             503, extra={"Retry-After": "10"})
        arquivo = None
        try:
            try:
                if vagas is None:
                    info = arq.stat()
                else:
                    arquivo = arq.open("rb")
                    info = os.fstat(arquivo.fileno())
            except OSError:
                return self.json({"erro": "arquivo temporariamente indisponível"}, 503,
                                 extra={"Retry-After": "60"})
            # A publicação substitui arquivos inteiros. Identifique a versão do arquivo aberto.
            tamanho = info.st_size
            etag = f'"{info.st_ino:x}-{info.st_mtime_ns:x}-{tamanho:x}"'
            intervalo = None
            if arquivo is not None and self.headers.get("If-Range", etag) == etag:
                intervalo = intervalo_download(self.headers.get("Range", ""), tamanho)
            inicio, fim = intervalo or (0, tamanho)
            if intervalo and inicio >= fim:
                return self.enviar(416, b"", "application/octet-stream",
                                   extra={"Content-Range": f"bytes */{tamanho}", "ETag": etag,
                                          "Accept-Ranges": "bytes"})
            if intervalo:
                arquivo.seek(inicio)
            self.send_response(206 if intervalo else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Range, ETag")
            if intervalo:
                self.send_header("Content-Range", f"bytes {inicio}-{fim-1}/{tamanho}")
            self.send_header("Content-Type", {".gz": "application/gzip", ".zip": "application/zip"}.get(arq.suffix, "application/vnd.sqlite3"))
            self.send_header("Content-Length", str(fim - inicio))
            self.send_header("Content-Disposition", f'attachment; filename="{arq.name}"')
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if arquivo is not None:
                restante = fim - inicio
                while restante and (bloco := arquivo.read(min(1 << 20, restante))):
                    self.wfile.write(bloco)
                    restante -= len(bloco)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            if arquivo is not None:
                arquivo.close()
            if vagas is not None:
                vagas.release()

    def servir_pronto(self, caminho, p):
        api = caminho.startswith("/api/")
        rota = caminho.removeprefix("/api/") if api else caminho[1:]
        prefixo = "pronto" if api else "analises"
        indice = rota == prefixo or rota.startswith(prefixo + "/")
        if not api and rota == "gastos":
            return False
        if not indice and rota not in prontos.ROTAS:
            return False
        con = prontos.abrir(publico.pasta())
        if con is None:
            if indice:
                raise consultas.SemBancoPublico("Análises em preparação. Tente novamente em alguns minutos.")
            return False
        try:
            if indice:
                tipo = rota.partition("/")[2]
                d = prontos.consultar(con, tipo, p, inteiro(p.get("pagina"), 1, 1, 1000000),
                                      inteiro(p.get("limite"), 30, 1, 50))
                if d is None:
                    if api:
                        self.json({"erro": "Análise não encontrada"}, 404)
                    else:
                        self.enviar(404, pagina("Não encontrada", '<h1>Análise não encontrada</h1><a href="/analises">Análises</a>'))
                elif api:
                    prefixar_links_analise(d, self.prefixo)
                    self.json(d)
                else:
                    self.enviar(200, html_analises(tipo, d, p))
                return True
            r = prontos.pagina_pronta(con, rota, p)
            if not r:
                return False
            self.enviar(200, r["dados"] if api else r["html"],
                        "application/json; charset=utf-8" if api else "text/html; charset=utf-8",
                        extra={"X-Acervo": "precalculado"}, mascarado=True)
            return True
        finally:
            con.close()

    def rotear_publico(self, c, p):
        if c == "/api/sql":
            return self.json(consultas.executar_sql(p.get("q")))
        if c == "/dados" and p.get("q"):
            try:
                resultado, erro = consultas.executar_sql(p["q"]), None
            except ValueError as e:
                resultado, erro = None, str(e)
            return self.enviar(200, html_dados(None, p, resultado, erro))
        con = consultas.abrir()
        try:
            limite = time.monotonic() + CONSULTA_MAX_S
            con.set_progress_handler(lambda: time.monotonic() > limite, 20000)
            rota = c.removeprefix("/api")
            if rota in ROTAS_RESUMOS:
                meta = consultas.meta(con)
                if meta.get("versao_esquema", 1) < 2:
                    raise consultas.SemBancoPublico("Novos resumos em preparação. Tente novamente em alguns minutos.")
                if rota == "/ficha":
                    if not p.get("id"):
                        raise ValueError("Informe id da compra")
                    d = resumos.detalhe(con, p["id"])
                    if d is None:
                        return (self.json({"erro": "Compra não encontrada"}, 404) if c.startswith("/api/")
                                else self.enviar(404, pagina("Compra não encontrada", GUIA_RESUMOS + "<h1>Compra não encontrada</h1>")))
                else:
                    d = resumos.listar(con, rota[1:], p, inteiro(p.get("pagina"), 1, 1, 1000000),
                                       inteiro(p.get("limite"), 40, 1, 200), referencia=meta.get("data_referencia"))
                d.update(gerado_em=meta["gerado_em"], execucao_id=meta["execucao_id"],
                         anos_detalhados=meta["anos_despesa_detalhada"])
                if c.startswith("/api/"):
                    return self.json(d)
                return self.enviar(200, html_resumo(rota[1:], d, p))
            if c == "/api/gastos":
                return self.json(consultas.gastos(con, p))
            if c == "/api/dados":
                return self.json(consultas.dicionario(con, prefixo=self.prefixo))
            if c == "/api/conciliacoes":
                return self.json(tabela_publica(con, "conciliacao", p, ("tipo", "ano", "status", "chave")))
            if c == "/api/alertas":
                return self.json(tabela_publica(con, "alerta", p, ("tipo", "ano")))
            return self.enviar(200, html_dados(con, p))
        finally:
            con.close()

    def rotear(self, con, c, p):
        m = re.fullmatch
        if c in ROTAS_PUBLICO:
            return self.rotear_publico(c, p)
        if c == "/":
            return self.enviar(200, html_inicio(con, p, self.base()))
        if c in ("/compras", "/api/compras"):
            con.execute("BEGIN")
            dados = compras(con, p.get("ano"))
            if c == "/api/compras":
                return self.json(dados)
            return self.enviar(200, html_compras(dados))
        if c in ("/regiao", "/api/regiao"):
            con.execute("BEGIN")
            dados = comparacao(con, p.get("ano"))
            if c == "/api/regiao":
                return self.json(dados)
            return self.enviar(200, html_comparacao(dados))
        if c in ("/servicos", "/api/servicos"):
            con.execute("BEGIN")
            dados = indicadores(con, p.get("ano"))
            if c == "/api/servicos":
                return self.json(dados)
            return self.enviar(200, html_servicos(dados))
        if c in ("/temas", "/api/temas"):
            con.execute("BEGIN")
            dados = temas(con, p.get("ano"))
            if c == "/api/temas":
                return self.json(dados)
            return self.enviar(200, html_temas(dados))
        if c in ("/painel", "/api/painel"):
            con.execute("BEGIN")
            dados = painel(con, p.get("ano"))
            if c == "/api/painel":
                return self.json(dados)
            return self.enviar(200, html_painel(dados))
        if c == "/api/saude":
            return self.json(saude(con))
        if c == "/busca":
            return self.enviar(200, html_busca(con, p))
        if c == "/sobre":
            return self.enviar(200, html_sobre(self.base()))
        if c == "/atualizacoes":
            return self.enviar(200, html_atualizacoes(con, p))
        if c == "/llms.txt":
            return self.enviar(200, llms_txt(self.base()), "text/plain; charset=utf-8")
        if c == "/favicon.ico" or c.startswith("/estatico/"):
            nome = "favicon.ico" if c == "/favicon.ico" else c[len("/estatico/"):]
            if nome not in ESTATICOS:        # só os arquivos da lista: nada de caminho vindo do pedido
                return self.enviar(404, pagina("Não encontrado", "<h1>Página não encontrada</h1>"))
            return self.enviar(200, (PASTA_ESTATICA / nome).read_bytes(), ESTATICOS[nome],
                               {"Cache-Control": "public, max-age=86400"})
        if c == "/robots.txt":
            return self.enviar(200, robots_txt(self.base()), "text/plain; charset=utf-8")
        if c == "/sitemap.xml":
            return self.enviar(200, sitemap_xml(con, self.base()), "application/xml; charset=utf-8")
        if x := m(r"/fonte/([a-z_]+)", c):
            return self.html_ou_404(html_fonte(con, x[1], p))
        if x := m(r"/registro/(\d+)", c):
            return self.html_ou_404(html_registro(con, int(x[1]), self.base()))
        if x := m(r"/atualizacoes/(\d+)", c):
            return self.html_ou_404(html_execucao(con, int(x[1]), p))
        # ---------- API
        if c == "/api":
            indice = api_indice(self.base())
            if self.prefixo:
                indice["paginas"] = {PREFIXO + u: dict(v, api=PREFIXO + v["api"])
                                     for u, v in indice["paginas"].items()}
                indice["endpoints"] = {PREFIXO + u: v for u, v in indice["endpoints"].items()}
            return self.json(indice)
        if c == "/api/fontes":
            return self.json({"fontes": info_fontes(con)})
        if c == "/api/registros":
            limite = inteiro(p.get("limite"), POR_PAGINA, 1, LIMITE_MAX)
            total, soma, pag, linhas, info = buscar_registros(con, p, limite)
            if p.get("formato") == "csv":
                return self.csv(linhas)
            return self.json({"total": total, "soma_valor": round(soma, 2) if soma is not None else None,
                              "soma_aviso": info["aviso"], "valores_ausentes": info["valores_ausentes"],
                              "soma_parcial": info["parcial"],
                              "pagina": pag, "limite": limite, "paginas": max(1, -(-total // limite)),
                              "registros": [registro_json(r, p.get("completo", "1") != "0") for r in linhas]})
        if x := m(r"/api/registros/(\d+)", c):
            r = con.execute("SELECT r.*, v.dados FROM registros r JOIN versoes v ON v.hash=r.hash WHERE r.id=?", (int(x[1]),)).fetchone()
            if not r:
                return self.json({"erro": "não encontrado"}, 404)
            return self.json({**registro_json(r), "citacao": citacao(r, self.base()),
                              "relacionados": relacionados(con, r), "historico": historico(con, r["id"])})
        if c == "/api/resumo":
            return self.json(resumo(con, p))
        if c == "/api/execucoes":
            limite = inteiro(p.get("limite"), POR_PAGINA, 1, LIMITE_MAX)
            pag = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
            w, a = ("WHERE fonte=?", [p["fonte"]]) if p.get("fonte") else ("", [])
            linhas = con.execute(f"SELECT * FROM execucoes {w} ORDER BY id DESC LIMIT ? OFFSET ?", [*a, limite, (pag - 1) * limite])
            return self.json({"execucoes": [{**dict(e), "escopos": json.loads(e["escopos"]), "brutos": json.loads(e["brutos"])} for e in linhas]})
        if x := m(r"/api/execucoes/(\d+)", c):
            e = con.execute("SELECT * FROM execucoes WHERE id=?", (int(x[1]),)).fetchone()
            if not e:
                return self.json({"erro": "não encontrado"}, 404)
            limite = inteiro(p.get("limite"), 200, 1, 2000)
            pag = inteiro(p.get("pagina"), 1, maximo=PAGINA_MAX)
            w, a = "WHERE e.execucao_id=?", [e["id"]]
            if p.get("tipo"):
                w += " AND e.tipo=?"; a.append(p["tipo"])
            evs = con.execute(f"SELECT e.tipo, e.hash_antes, e.hash_depois, r.id AS registro_id, r.fonte, r.chave, r.titulo "
                              f"FROM eventos e JOIN registros r ON r.id=e.registro_id {w} ORDER BY e.id LIMIT ? OFFSET ?",
                              [*a, limite, (pag - 1) * limite])
            return self.json({**dict(e), "escopos": json.loads(e["escopos"]), "brutos": json.loads(e["brutos"]),
                              "eventos": [dict(v) for v in evs], "pagina": pag, "limite": limite})
        if c == "/api/auditoria/verificar":
            r = auditoria(con)
            if r is None:
                return self.json({"erro": "verificação em andamento; tente de novo em um minuto"}, 503)
            return self.json(r)
        if c == "/api/auditoria/selo":
            return self.json(selo_atual(con, self.base()))
        if c.startswith("/api"):
            return self.json({"erro": "endereço não existe", "veja": "/api"}, 404)
        self.enviar(404, pagina("Não encontrado", "<h1>Página não encontrada</h1><p><a href='/'>Voltar ao acervo</a></p>"))

    def html_ou_404(self, corpo):
        if corpo is None:
            return self.enviar(404, pagina("Não encontrado", "<h1>Não encontrado</h1><p><a href='/'>Voltar ao acervo</a></p>"))
        self.enviar(200, corpo)

    def csv(self, linhas):
        buf = io.StringIO()
        dados = [mascarar_obj(json.loads(r["dados"])) for r in linhas]      # campo a campo, como no JSON
        campos = ["id", "fonte", "removido_na_origem"]
        originais = {k for d in dados for k in d}
        nomes = {}
        for k in sorted(originais):
            nome = k
            if k in campos:
                nome = "dados_" + k
                while nome in originais or nome in campos:
                    nome = "dados_" + nome
            nomes[k] = nome
            campos.append(nome)
        w = csv.DictWriter(buf, fieldnames=campos, extrasaction="ignore")
        w.writeheader()
        for r, d in zip(linhas, dados):
            w.writerow({"id": r["id"], "fonte": r["fonte"], "removido_na_origem": r["removido"],
                        **{nomes[k]: v for k, v in d.items()}})
        self.enviar(200, "﻿" + buf.getvalue(), "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="acervo.csv"'}, mascarado=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--porta", type=int, default=8430)
    ap.add_argument("--previa-psol", action="store_true", help="Mostra a página institucional em localhost")
    a = ap.parse_args()
    banco.conectar().close()   # cria o banco se ainda não existir
    srv = ThreadingHTTPServer((a.host, a.porta), Manipulador)
    srv.previa_psol = a.previa_psol and a.host == "127.0.0.1"
    srv.daemon_threads = True
    print(f"Acervo no ar em http://{a.host}:{a.porta}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
