"""Rotina de coleta: baixa, limpa, compara com o que já existe e registra tudo na cadeia de auditoria.

Uso (de dentro da pasta transparencia/):
  python3 -m acervo.coletar                       # todas as fontes, período recente
  python3 -m acervo.coletar --fontes pncp_contratos,pncp_licitacoes
  python3 -m acervo.coletar --desde 2021          # carga histórica
  python3 -m acervo.coletar --novas --desde 2021  # carga histórica só das fontes que nunca foram coletadas
  python3 -m acervo.coletar --pendentes           # repete os períodos que falharam e ainda não foram recuperados
  python3 -m acervo.coletar --verificar           # confere a cadeia de auditoria
"""
import argparse
import datetime as dt
import gzip
import json
import re
import sys
import time
import traceback

from . import banco
from .banco import canonico, sha256
from .fontes import FONTES, VIZINHOS, SOMENTE_HISTORICO, sem_acento
from .regiao import FORA_DA_COMPARACAO
from .novas_fontes import liberar_hosts
from .privacidade import mascarar_obj

# Proteções contra a origem devolver dados incompletos (instabilidade, página faltando, formato novo).
# Valem para qualquer tamanho de período: antes havia um mínimo de 10 itens, que deixava sem proteção
# as fontes pequenas (SINISA, IEG-M, obras, séries regionais).
LIMITE_REMOCAO = 0.5    # recusa o período se metade ou mais dos itens ativos sumiu de uma vez
MIN_ATIVOS = 2          # com 1 item ativo não há "metade": a troca de um item só passa
LIMITE_CAMPOS = 0.5     # recusa se mais da metade dos itens conhecidos perdeu um campo preenchido
MIN_COMUNS_CAMPOS = 3   # mínimo de itens em comum para comparar campos

# Códigos de saída de python -m acervo.coletar
SAIDA_OK = 0            # tudo coletado (ok ou alerta)
SAIDA_TODAS_FALHARAM = 1
SAIDA_PARCIAL = 2       # rodou, mas alguma fonte ou período falhou (fica pendente)
SAIDA_PULADA = 75       # outra coleta segurava a trava: nada foi feito (EX_TEMPFAIL)
PRAZO_ROTINA_MIN = 120  # prazo por fonte na coleta de rotina; os períodos que sobram ficam pendentes
MSG_PRAZO = "não tentado: prazo da fonte esgotado"


def agora():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def travar(esperar=False):
    """Impede duas coletas ao mesmo tempo (só no Linux; no Windows segue sem trava).
    Com esperar=True aguarda a coleta em andamento terminar, em vez de desistir."""
    try:
        import fcntl
    except ImportError:
        return None
    banco.PASTA_DADOS.mkdir(parents=True, exist_ok=True)
    f = open(banco.PASTA_DADOS / "coleta.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if not esperar:
            print("Outra coleta está rodando; saindo sem coletar.")
            sys.exit(SAIDA_PULADA)
        print("Outra coleta está rodando; aguardando terminar.", flush=True)
        fcntl.flock(f, fcntl.LOCK_EX)
    return f


def fontes_sem_coleta(con, ids):
    """Das fontes pedidas, as que ainda não têm nenhuma coleta concluída (ok, parcial ou alerta)."""
    feitas = {r[0] for r in con.execute("SELECT DISTINCT fonte FROM execucoes WHERE status IN ('ok','parcial','alerta')")}
    return [i for i in ids if i not in feitas]


def escopos_de_tipos_novos(con, fonte, hoje, desde):
    """Para fonte composta (a regional), os períodos dos tipos de dado que nunca foram coletados.
    Assim um tipo acrescentado depois ganha a carga histórica no deploy, sem refazer os que já existem."""
    if not hasattr(fonte, "tipos"):
        return []
    vistos = set()
    for (escopos,) in con.execute(
            "SELECT escopos FROM execucoes WHERE fonte=? AND status IN ('ok','parcial','alerta')", (fonte.id,)):
        for e in json.loads(escopos):
            partes = e.split("-", 2)
            if len(partes) == 3:
                vistos.add(partes[1])
    novos = set(fonte.tipos) - vistos
    if not novos:
        return []
    return [e for e in fonte.escopos_padrao(hoje, desde) if e.count("-") >= 2 and e.split("-", 2)[1] in novos]


def guardar_bruto(inicio, fonte_id, escopo, bruto):
    dia = inicio[:10].replace("-", "/")
    rel = f"brutos/{dia}/{inicio[11:19].replace(':', '')}-{fonte_id}-{escopo}.json.gz"
    arq = banco.PASTA_DADOS / rel
    arq.parent.mkdir(parents=True, exist_ok=True)
    arq.write_bytes(gzip.compress(bruto, mtime=0))
    return {"arquivo": rel, "escopo": escopo, "bytes": len(bruto), "sha256": sha256(arq.read_bytes())}


MAX_REPETICOES = 3   # um período que falha seguidas vezes deixa de ser repetido sozinho


def escopos_pendentes(con, fonte_id):
    """Períodos desta fonte que falharam ao baixar e não foram coletados com sucesso depois.

    Lê o registro de coletas na ordem: uma falha marca o período, um sucesso posterior desmarca.
    A coleta de rotina só pede o período recente, então um ano que falhou na carga histórica ficaria faltando."""
    falhas = {}
    for escopos, mensagem in con.execute(
            "SELECT escopos, mensagem FROM execucoes WHERE fonte=? AND status != 'rodando' ORDER BY id", (fonte_id,)):
        pedidos = json.loads(escopos)
        com_erro, sem_tentar = set(), set()
        for linha in (mensagem or "").split("\n"):
            escopo, sep, resto = linha.partition(": ")
            if not sep or escopo not in pedidos or "remoção não aplicada por segurança" in resto:
                continue
            (sem_tentar if MSG_PRAZO in resto else com_erro).add(escopo)
        for e in pedidos:
            if e in com_erro:
                falhas[e] = falhas.get(e, 0) + 1
            elif e in sem_tentar:
                falhas[e] = falhas.get(e, 0)      # pendente, mas não conta como tentativa
            else:
                falhas.pop(e, None)
    return [e for e, n in falhas.items() if n < MAX_REPETICOES]


VAZIOS = (None, "", [], {})


_NUMERO = re.compile(r"(?<![\d./])(\d{1,3}(?:\.\d{3})+|\d{1,6})\s*/\s*(\d{4}|\d{2})(?![\d/])")


def numero_normalizado(numero, ano):
    """'083', '21' -> '83/2021'; '1.234', '2024' -> '1234/2024'. Ano de 2 dígitos vira 20AA.
    Devolve None quando o 'ano' não é um ano plausível (CNPJ 46.634.218/0001, por exemplo)."""
    if len(ano) == 4 and not ano.startswith(("19", "20")):
        return None
    n = int(numero.replace(".", ""))
    a = int(ano)
    return f"{n}/{a + 2000 if a < 100 else a}"


def texto_busca(dados):
    """Texto da coluna registros.busca: todos os campos, sem acento, mais os números no formato N/AAAA
    marcados como #N/AAAA#, para que 83/2021, 083/2021 e 83/21 se achem."""
    texto = sem_acento(" ".join(str(v) for v in dados.values() if v not in (None, "")))
    numeros = sorted({n for m in _NUMERO.finditer(texto) if (n := numero_normalizado(m[1], m[2]))})
    return texto + ("".join(f" #{n}#" for n in numeros) if numeros else "")


def ativos_do_escopo(con, fonte_id, escopo):
    """Itens ativos do período, com os dados da versão atual."""
    linhas = con.execute(
        "SELECT r.chave, v.dados FROM registros r JOIN versoes v ON v.hash = r.hash "
        "WHERE r.fonte = ? AND r.escopo = ? AND r.removido = 0", (fonte_id, escopo)).fetchall()
    antigos = {c: json.loads(d) for c, d in linhas}
    # Uma mudança no grupo regional não é uma remoção publicada pelo SUS.
    if fonte_id == "regiao" and escopo == "consultas":
        antigos = {c: d for c, d in antigos.items() if c.split("-", 1)[0] in VIZINHOS}
    return antigos


def conferir(con, fonte_id, escopo, itens):
    """Motivo para não gravar a coleta deste período, ou None se ela parece sã.

    Roda ANTES de qualquer gravação: se o período é recusado, nada dele é escrito (nem itens novos
    nem alterações), e a última coleta boa continua inteira. Compara com o que o acervo já tem:
    - metade ou mais dos itens ativos sumiu (resposta truncada, página faltando) ou foi trocada por
      outros (a forma da chave mudou);
    - a maioria dos itens conhecidos voltou sem um campo que antes vinha preenchido (formato mudou).
    O arquivo bruto fica guardado para diagnóstico. Depois de conferir a origem à mão, --forcar grava."""
    if not itens:
        return None      # período vazio é tratado em aplicar(): nada é removido
    antigos = ativos_do_escopo(con, fonte_id, escopo)
    if not antigos:
        return None      # período novo: não há com o que comparar
    novos = dict(itens)
    comuns = [c for c in novos if c in antigos]
    campos, com_perda = {}, 0
    for c in comuns:
        perdidos = [k for k, v in antigos[c].items() if v not in VAZIOS and novos[c].get(k) in VAZIOS]
        com_perda += bool(perdidos)
        for k in perdidos:
            campos[k] = campos.get(k, 0) + 1
    if len(comuns) >= MIN_COMUNS_CAMPOS and com_perda > LIMITE_CAMPOS * len(comuns):
        quais = ", ".join(sorted(campos, key=campos.get, reverse=True)[:4])
        return (f"{com_perda} de {len(comuns)} itens conhecidos voltaram sem campos que tinham antes ({quais}); "
                f"a origem pode ter mudado de formato")
    sumiram, entraram = len(antigos) - len(comuns), len(novos) - len(comuns)
    if len(antigos) >= MIN_ATIVOS and sumiram >= LIMITE_REMOCAO * len(antigos):
        if entraram and entraram * 2 >= sumiram:
            return (f"{sumiram} de {len(antigos)} itens conhecidos sumiram e {entraram} outros apareceram no lugar; "
                    f"a identificação dos itens na origem pode ter mudado")
        return (f"{sumiram} de {len(antigos)} itens conhecidos não vieram da origem; "
                f"a resposta pode estar incompleta")
    return None


def aplicar(con, execucao_id, fonte_id, escopo, itens, quando, cont, avisos):
    """Grava um período já aceito por conferir() (ou forçado). Período vazio nunca remove nada."""
    existentes = {r["chave"]: r for r in con.execute(
        "SELECT id, chave, escopo, hash, removido FROM registros WHERE fonte = ?", (fonte_id,))}
    vistos = set()
    for chave, dados in itens:
        vistos.add(chave)
        dados = mascarar_obj(dados)     # CPF dentro de nome ou objeto não entra no acervo
        texto = canonico(dados)
        h = sha256(texto)
        con.execute("INSERT OR IGNORE INTO versoes(hash, dados) VALUES (?, ?)", (h, texto))
        busca = texto_busca(dados)
        cols = (escopo, h, dados.get("data"), dados.get("valor"), dados.get("orgao"), dados.get("pessoa"),
                dados.get("titulo"), busca)
        r = existentes.get(chave)
        if r is None:
            cur = con.execute(
                "INSERT INTO registros(fonte, chave, escopo, hash, data, valor, orgao, pessoa, titulo, busca, "
                "primeira_execucao, ultima_execucao, alterado_em) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fonte_id, chave, *cols, execucao_id, execucao_id, quando))
            evento = ("novo", None, h, cur.lastrowid)
        elif r["removido"] or r["hash"] != h:
            con.execute(
                "UPDATE registros SET escopo=?, hash=?, data=?, valor=?, orgao=?, pessoa=?, titulo=?, busca=?, "
                "ultima_execucao=?, alterado_em=?, removido=0 WHERE id=?", (*cols, execucao_id, quando, r["id"]))
            evento = ("reaparecido" if r["removido"] else "alterado", r["hash"], h, r["id"])
        else:
            con.execute("UPDATE registros SET ultima_execucao=?, escopo=? WHERE id=?", (execucao_id, escopo, r["id"]))
            continue
        con.execute("INSERT INTO eventos(execucao_id, registro_id, tipo, hash_antes, hash_depois) VALUES (?,?,?,?,?)",
                    (execucao_id, evento[3], evento[0], evento[1], evento[2]))
        cont[{"novo": "novos", "alterado": "alterados", "reaparecido": "reaparecidos"}[evento[0]]] += 1

    ativos = [r for r in existentes.values() if r["escopo"] == escopo and not r["removido"]]
    # Uma mudança no grupo regional não é uma remoção publicada pelo SUS.
    if fonte_id == "regiao" and escopo == "consultas":
        ativos = [r for r in ativos if r["chave"].split("-", 1)[0] in VIZINHOS]
    sumiram = [r for r in ativos if r["chave"] not in vistos]
    if not sumiram:
        return
    if not itens:
        avisos.append(f"{escopo}: {len(sumiram)} de {len(ativos)} itens não vieram da origem; "
                      f"remoção não aplicada por segurança (pode ser falha temporária)")
        return
    for r in sumiram:
        con.execute("UPDATE registros SET removido=1, alterado_em=? WHERE id=?", (quando, r["id"]))
        con.execute("INSERT INTO eventos(execucao_id, registro_id, tipo, hash_antes, hash_depois) "
                    "VALUES (?,?,'removido',?,NULL)", (execucao_id, r["id"], r["hash"]))
        cont["removidos"] += 1


def executar_fonte(con, fonte, escopos, forcar=False, prazo=None):
    """prazo: segundos para esta fonte. Os períodos que não couberem ficam como pendentes, sem contar
    como falha, para a trava de coleta não ficar presa por horas e as coletas do cron não se perderem."""
    inicio = agora()
    t0 = time.monotonic()
    liberar_hosts()
    baixados, avisos, erros = [], [], []
    for escopo in escopos:          # baixa tudo antes de abrir a transação
        if prazo and time.monotonic() - t0 > prazo:
            erros.append(f"{escopo}: {MSG_PRAZO}")
            print(f"  {fonte.id} {escopo}: PULADO (prazo de {prazo // 60:.0f} min esgotado)", file=sys.stderr)
            continue
        try:
            bruto = fonte.baixar(escopo)
            itens = fonte.limpar(escopo, bruto)
            baixados.append((escopo, bruto, itens))
            print(f"  {fonte.id} {escopo}: {len(itens)} itens")
        except Exception as e:
            erros.append(f"{escopo}: {e}")
            print(f"  {fonte.id} {escopo}: ERRO {e}", file=sys.stderr)
            traceback.print_exc()

    cont = dict(lidos=sum(len(i) for _, _, i in baixados), novos=0, alterados=0, removidos=0, reaparecidos=0)
    with con:   # uma transação por execução: ou entra tudo, ou nada
        anterior = con.execute("SELECT hash FROM execucoes ORDER BY id DESC LIMIT 1").fetchone()
        hash_anterior = anterior["hash"] if anterior else banco.HASH_ZERO
        cur = con.execute(
            "INSERT INTO execucoes(fonte, escopos, inicio, fim, status, hash_eventos, hash_anterior, hash) "
            "VALUES (?, ?, ?, '', 'rodando', '', ?, '')", (fonte.id, json.dumps(escopos), inicio, hash_anterior))
        eid = cur.lastrowid
        brutos = []
        for escopo, bruto, itens in baixados:
            brutos.append(guardar_bruto(inicio, fonte.id, escopo, bruto))
            motivo = None if forcar else conferir(con, fonte.id, escopo, itens)
            if motivo:
                avisos.append(f"{escopo}: coleta não gravada por segurança: {motivo}. "
                              f"Mantida a última coleta boa (para gravar assim mesmo: --forcar)")
                print(f"  {fonte.id} {escopo}: RECUSADA {motivo}", file=sys.stderr)
                continue
            aplicar(con, eid, fonte.id, escopo, itens, inicio, cont, avisos)
        status = "erro" if erros and not baixados else ("parcial" if erros else ("alerta" if avisos else "ok"))
        mensagem = "\n".join(erros + avisos) or None
        con.execute("UPDATE execucoes SET fim=?, status=?, lidos=?, novos=?, alterados=?, removidos=?, "
                    "reaparecidos=?, mensagem=?, brutos=? WHERE id=?",
                    (agora(), status, cont["lidos"], cont["novos"], cont["alterados"], cont["removidos"],
                     cont["reaparecidos"], mensagem, json.dumps(brutos, ensure_ascii=False), eid))
        con.execute("UPDATE execucoes SET hash_eventos=? WHERE id=?", (banco.hash_eventos(con, eid), eid))
        linha = con.execute("SELECT * FROM execucoes WHERE id=?", (eid,)).fetchone()
        con.execute("UPDATE execucoes SET hash=? WHERE id=?", (banco.selo(linha), eid))
    print(f"  -> execução {eid} [{status}] lidos={cont['lidos']} novos={cont['novos']} "
          f"alterados={cont['alterados']} removidos={cont['removidos']} reaparecidos={cont['reaparecidos']}")
    return status


def escopos_comparativos(fonte, escopos):
    """Evita baixar documentos individuais dos vizinhos, inclusive nas repetições."""
    def incluir(e):
        if e == "consultas":
            return True
        _, tipo, periodo = e.split("-", 2)
        if tipo == "economia":
            return periodo in ("pam", "cempre_2022")
        return tipo in fonte.tipos and fonte.tipos[tipo].id not in FORA_DA_COMPARACAO
    return [e for e in escopos if incluir(e)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fontes", help="ids separados por vírgula: " + ", ".join(FONTES))
    ap.add_argument("--desde", type=int, help="ano inicial para carga histórica")
    ap.add_argument("--escopos", help="escopos exatos, separados por vírgula (ex.: 2026-10 ou 2026)")
    ap.add_argument("--novas", action="store_true",
                    help="só as fontes que nunca tiveram coleta concluída; espera a coleta em andamento terminar")
    ap.add_argument("--pendentes", action="store_true",
                    help="repete os períodos que falharam ao baixar e não foram recuperados depois; "
                         "espera a coleta em andamento terminar")
    ap.add_argument("--forcar", action="store_true",
                    help="grava mesmo quando a conferência recusaria (formato novo ou muitos itens sumidos); "
                         "use só depois de conferir a origem à mão. Período vazio nunca remove nada")
    ap.add_argument("--prazo", type=float,
                    help=f"minutos por fonte (padrão: {PRAZO_ROTINA_MIN} na coleta de rotina, sem prazo nas cargas); "
                         "os períodos que sobram ficam pendentes")
    ap.add_argument("--verificar", action="store_true", help="só confere a cadeia de auditoria")
    a = ap.parse_args()

    if a.verificar:
        r = banco.verificar_cadeia(banco.conectar())
        print(json.dumps(r, ensure_ascii=False, indent=2))
        sys.exit(0 if r["ok"] else 1)

    ids = ([i.strip() for i in a.fontes.split(",")] if a.fontes else
           [fid for fid in FONTES if fid not in SOMENTE_HISTORICO])
    desconhecidas = [i for i in ids if i not in FONTES]
    if desconhecidas:
        ap.error("fonte desconhecida: " + ", ".join(desconhecidas))
    if a.escopos and (a.novas or a.pendentes):
        ap.error("--escopos não combina com --novas nem --pendentes")
    trava = travar(esperar=a.novas or a.pendentes)  # noqa: F841 (mantida aberta até o fim)
    con = banco.conectar()
    hoje = dt.date.today()
    if a.novas or a.pendentes:
        # Só depois de obter a trava: a coleta que estava rodando pode ter resolvido parte do trabalho.
        novas = set(fontes_sem_coleta(con, ids))
        plano = []
        for fid in ids:
            if fid in novas and a.novas:
                plano.append((fid, None))       # carga completa da fonte
            else:
                pend = escopos_pendentes(con, fid) if a.pendentes else []
                if a.novas:
                    pend += [e for e in escopos_de_tipos_novos(con, FONTES[fid], hoje, a.desde) if e not in pend]
                if pend:
                    plano.append((fid, pend))
        if not plano:
            print(f"[{agora()}] nenhuma fonte nova nem período pendente")
            sys.exit(SAIDA_OK)
    else:
        plano = [(fid, a.escopos.split(",") if a.escopos else None) for fid in ids]
    ids = [fid for fid, _ in plano]
    rotina = not (a.desde or a.escopos or a.novas or a.pendentes)
    prazo_min = a.prazo if a.prazo is not None else (PRAZO_ROTINA_MIN if rotina else 0)
    estados = []
    print(f"[{agora()}] coleta iniciada: {', '.join(ids)}", flush=True)
    for fid, escopos in plano:
        fonte = FONTES[fid]
        # Os períodos padrão são calculados na vez de cada fonte (algumas consultam a origem para isso).
        periodos = escopos or fonte.escopos_padrao(hoje, a.desde)
        if fid == "regiao" and not a.escopos:
            periodos = escopos_comparativos(fonte, periodos)
            if not periodos:
                continue
        estados.append(executar_fonte(con, fonte, periodos, a.forcar,
                                      prazo=prazo_min * 60 or None))
    print(f"[{agora()}] coleta terminada")
    sys.exit(codigo_saida(estados))


def codigo_saida(estados):
    """0 se tudo foi coletado, 1 se todas as fontes falharam, 2 se alguma fonte ou período falhou."""
    if estados and all(e == "erro" for e in estados):
        return SAIDA_TODAS_FALHARAM
    if any(e in ("erro", "parcial") for e in estados):
        return SAIDA_PARCIAL
    return SAIDA_OK


if __name__ == "__main__":
    main()
