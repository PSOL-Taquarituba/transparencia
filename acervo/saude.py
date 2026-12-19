"""Situação de cada fonte, calculada do registro de coletas: a última rodada deu certo? está em dia?

Quando uma origem muda de formato ou sai do ar, a coleta falha ou é recusada pelas conferências
de acervo.coletar, e o site continua mostrando a última coleta boa. Este módulo é o que torna
isso visível, em /atualizacoes, na página da coleção e em /api/saude.
"""
import datetime as dt
import re
from pathlib import Path

from .fontes import FONTES, SOMENTE_HISTORICO

PRAZO_PADRAO = 10
RUINS = ("falhou", "atenção", "atrasada", "sem coleta")
MENSAIS = {"tce_despesas", "tce_receitas", "prefeitura_cargos", "camara_cargos", "sus_atendimentos"}


def ultima_competencia(con, fonte):
    # O mês do arquivo do TCE pode diferir da data do lançamento. No SUS o lote é anual.
    campo = "data" if fonte == "sus_atendimentos" else "escopo"
    for (valor,) in con.execute(f"SELECT {campo} FROM registros WHERE fonte=? AND removido=0 "
                                f"AND {campo} IS NOT NULL ORDER BY {campo} DESC", (fonte,)):
        mes = valor[:7] if campo == "data" else valor
        if re.fullmatch(r"[12][0-9]{3}-(0[1-9]|1[0-2])", mes):
            return mes
    return None


def prazos(texto=None):
    """Dias sem coleta concluída a partir dos quais a fonte conta como atrasada.
    Lido das linhas de agendamento do instalar.sh, para não haver uma segunda lista para manter:
    agenda mensal tolera 40 dias, semanal 10, diária ou mais frequente 3."""
    if texto is None:
        try:
            texto = (Path(__file__).resolve().parent.parent / "instalar.sh").read_text(encoding="utf-8")
        except OSError:
            texto = ""
    out = {}
    for linha in texto.splitlines():
        m = re.match(r"\s*(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+\S*coletar\.sh\s+--fontes\s+(\S+)", linha)
        if not m:
            continue
        dia_mes, dia_semana = m.group(3), m.group(5)
        prazo = 40 if dia_mes != "*" else (10 if dia_semana != "*" else 3)
        for fid in m.group(6).split(","):
            out[fid] = min(prazo, out.get(fid, prazo))
    return out


def saude(con, agora=None):
    agora = agora or dt.datetime.now().astimezone()
    limite = prazos()
    ultima = {r["fonte"]: r for r in con.execute(
        "SELECT * FROM execucoes WHERE id IN (SELECT MAX(id) FROM execucoes WHERE status != 'rodando' GROUP BY fonte)")}
    boa = {r["fonte"]: r for r in con.execute(
        "SELECT fonte, MAX(id) id, MAX(inicio) inicio FROM execucoes WHERE status IN ('ok','parcial','alerta') GROUP BY fonte")}
    fontes = []
    for f in FONTES.values():
        if f.id in SOMENTE_HISTORICO:
            continue
        u, b = ultima.get(f.id), boa.get(f.id)
        prazo = limite.get(f.id, PRAZO_PADRAO)
        dias = None
        if b:
            dias = (agora - dt.datetime.fromisoformat(b["inicio"])).days
        if not u:
            estado = "sem coleta"
        elif u["status"] == "erro":
            estado = "falhou"
        elif u["status"] in ("parcial", "alerta"):
            estado = "atenção"
        elif dias is not None and dias > prazo:
            estado = "atrasada"
        else:
            estado = "ok"
        fontes.append({
            "id": f.id, "nome": f.nome, "estado": estado,
            "ultima_execucao": u["id"] if u else None, "ultima_situacao": u["status"] if u else None,
            "ultima_tentativa": u["inicio"] if u else None, "mensagem": u["mensagem"] if u else None,
            "ultima_coleta_boa": b["inicio"] if b else None, "execucao_boa": b["id"] if b else None,
            "dias_desde_coleta_boa": dias, "prazo_dias": prazo})
        if f.id in MENSAIS:
            fontes[-1]["ultima_competencia"] = ultima_competencia(con, f.id)
    resumo = {}
    for x in fontes:
        resumo[x["estado"]] = resumo.get(x["estado"], 0) + 1
    return {"gerado_em": agora.isoformat(timespec="seconds"), "tudo_em_dia": set(resumo) <= {"ok"},
            "resumo": resumo, "fontes": fontes,
            "como_ler": "ok: última coleta concluída e dentro do prazo. atenção: a última coleta trouxe só parte "
                        "ou foi recusada pelas conferências (ver mensagem). falhou: a última tentativa não trouxe nada. "
                        "atrasada: sem coleta concluída além do prazo. Em todos os casos o site segue mostrando "
                        "a última coleta boa. Nas séries mensais acompanhadas, ultima_competencia informa o mês "
                        "mais recente com registros ativos (AAAA-MM). Pode haver lacunas e o mês pode estar incompleto."}
