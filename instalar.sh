#!/usr/bin/env bash
# Instala ou atualiza o acervo no servidor. Pode rodar quantas vezes quiser.
# - agenda as coletas, o vigia do site e o deploy automático (atualizar.sh) no crontab do usuário (não precisa de sudo)
# - reinicia o site para carregar o código novo
# - na primeira vez, dispara a carga histórica em segundo plano
# - nas seguintes, dispara a carga histórica só das fontes que ainda não têm nenhuma coleta (fonte nova no código)
#   e repete os períodos que falharam ao baixar e ainda não foram recuperados
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
sed -i 's/\r$//' ./*.sh          # caso algum arquivo tenha vindo com fim de linha do Windows
chmod +x ./*.sh
mkdir -p dados/logs

TMP="$(mktemp)"
crontab -l 2>/dev/null | sed '/# >>> acervo-transparencia/,/# <<< acervo-transparencia/d' > "$TMP" || true
cat >> "$TMP" <<EOF
# >>> acervo-transparencia (gerenciado por $DIR/instalar.sh; não edite à mão)
@reboot     $DIR/servidor.sh
*/5 * * * * $DIR/servidor.sh
*/5 * * * * $DIR/atualizar.sh
15 */3 * * * $DIR/coletar.sh --fontes pncp_contratos,pncp_licitacoes,pncp_atas
40 5 * * *  $DIR/coletar.sh --fontes tce_despesas,tce_receitas,prefeitura_diario,prefeitura_licitacoes,prefeitura_legislacao,prefeitura_concursos,camara_proposicoes,pncp_aditivos,pncp_itens
10 4 * * 1  $DIR/coletar.sh --fontes ibge_cidade,ibge_esgoto,ibge_domicilios,ibge_demografia,ibge_economia,ibge_ipca,tesouro_dca,tesouro_fiscal,inep_escola,fnde_pnae,fnde_pnate,prefeitura_cargos,camara_cargos,sus_atendimentos,sus_cnes,mds_protecao,tce_obras,transferegov
0 1 * * 3  $DIR/coletar.sh --fontes regiao
20 2 8 * * $DIR/coletar.sh --fontes sinisa_esgoto,sinisa_agua,sinisa_residuos,sinisa_drenagem,cgu_emendas,tce_iegm,tse_eleicoes
30 3 * * 0  $DIR/coletar.sh --verificar
0 2 * * 0  $DIR/coletar.sh --fontes tce_despesas_detalhe
30 7 * * *  $DIR/publicar.sh
# <<< acervo-transparencia
EOF
crontab "$TMP"
rm -f "$TMP"
echo "crontab atualizado."

pkill -f "acervo.servidor" 2>/dev/null || true
sleep 1
./servidor.sh
sleep 2
if ! pgrep -f "acervo.servidor" >/dev/null; then
  echo "ERRO: o site não subiu. Veja $DIR/dados/logs/servidor.log"; exit 1
fi
# Processo vivo não basta: confere se as páginas e a API respondem com conteúdo válido.
# Se não responderem, sai com erro e o atualizar.sh volta para a versão anterior.
if ! python3 -B -m acervo.checar_site --base "http://127.0.0.1:${ACERVO_PORTA:-8430}" --tentativas 10 --intervalo 3; then
  echo "ERRO: o site subiu mas não responde direito. Veja $DIR/dados/logs/servidor.log"; exit 1
fi
echo "site no ar: http://$(hostname -I | awk '{print $1}'):${ACERVO_PORTA:-8430}"

if [ ! -f dados/.carga_inicial ]; then
  echo "primeira instalação: carga histórica desde 2021 em segundo plano (pode levar ~40 min)."
  echo "acompanhe com: tail -f $DIR/dados/logs/coleta.log"
  # O marcador só é gravado se a carga rodou de fato: 0 = tudo coletado, 2 = rodou com períodos que falharam
  # (ficam pendentes e o --pendentes dos próximos deploys refaz). 75 = outra coleta segurava a trava e nada
  # foi feito; 1 = todas as fontes falharam. Nesses casos o próximo deploy tenta a carga de novo.
  nohup bash -c './coletar.sh --desde 2021; rc=$?; if [ $rc -eq 0 ] || [ $rc -eq 2 ]; then touch dados/.carga_inicial; fi; ./publicar.sh' >/dev/null 2>&1 &
else
  # Fonte acrescentada depois da primeira instalação: o cron só traz o período recente, então a carga
  # histórica dela é feita aqui, junto com os períodos que falharam antes (ex.: limite de pedidos do PNCP).
  # Se outra coleta estiver rodando, espera na fila. Sem nada a fazer, sai na hora.
  # Depois, o banco público (/dados, /api/gastos, /api/sql) é refeito com o código novo.
  nohup bash -c './coletar.sh --novas --pendentes --desde 2021; ./publicar.sh' >/dev/null 2>&1 &
fi
