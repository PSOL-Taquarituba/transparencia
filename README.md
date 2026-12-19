# Acervo de Transparência de Taquarituba/SP

Rotina 100% por script (sem agentes) que baixa dados de transparência, limpa, guarda com histórico
auditável e serve um site simples (estilo acervo) e uma API JSON para agentes de IA.
Só usa a biblioteca padrão do Python 3, sem `pip install`.

O [checklist de dados municipais](TODO.md) separa registros do banco, arquivos de pesquisa, fontes e pendências por cidade. Atualize a cobertura após a coleta com `python -m acervo.inventario`.

## Análises pré-calculadas

[Índice para leitura](https://psoltaquarituba.com.br/transparencia/analises) · [Catálogo JSON](https://psoltaquarituba.com.br/transparencia/api/pronto) · [CSV e JSONL](https://psoltaquarituba.com.br/transparencia/dados/analises.zip) · [SQLite de análises](https://psoltaquarituba.com.br/transparencia/dados/analises.sqlite)

O comando `python -B -m acervo.publico` gera o banco principal e os produtos de análise a partir da mesma transação de leitura. No servidor, `publicar.sh` usa uma trava de escrita. Roda no deploy, diariamente e após as coletas agendadas. A opção `--se-mudou` reaproveita a publicação do mesmo dia de Brasília se o último evento permanece igual, o catálogo confere com o manifesto e os quatro arquivos de download têm os tamanhos registrados. Arquivos ausentes ou truncados provocam nova geração. Essa conferência de tamanho não detecta alterações que preservem o tamanho do arquivo. Não há chamadas a modelos de IA.

O servidor lê HTML e JSON já calculados dos painéis de cidade, compras, temas, serviços e região, das fichas de compra e dos pagamentos por ano. Também prepara JSON de gastos por ano, função e subfunção. O cabeçalho `X-Acervo: precalculado` identifica essas respostas. Os demais filtros seguem disponíveis sob demanda. A saúde da coleta continua ao vivo. A data e a execução da publicação constam no catálogo e nos dados.

Use `/analises/<tipo>` ou `/api/pronto/<tipo>`. A lista aceita `q`, `pagina`, `limite` (até 50) e `completo=1`. Para uma ficha, use `?id=` com o identificador retornado. O filtro `ano` vale para registros de ano único. Séries de vários anos vêm completas.

| Tipo | Conteúdo e limites |
|---|---|
| fornecedores | CNPJ, histórico mensal, órgãos, áreas, termos, contratos e itens homologados. O denominador da participação inclui todos os pagamentos da série mensal. |
| contratos | Um registro por controle do PNCP. Pagamentos com a mesma compra e CNPJ são candidatos apenas se existe um único contrato para o par. Sem confirmação, o valor pago pelo contrato fica nulo. |
| precos | Histórico unitário por descrição e unidade. Exclui preços ausentes, não positivos e descrições possivelmente truncadas. Datas de publicação da compra, valores nominais. |
| concentracao | Participação dos 5, 10 e 20 maiores entre os CNPJs identificados, incluindo órgãos públicos. Não somar recortes. |
| orcamento | Dotação inicial e atualizada, previsão, arrecadação, empenho, liquidação e pagamento do RREO. Período indicado em bimestres. |
| mudancas | Eventos diários, janelas de 1, 7 e 30 dias, amostra de alterações e remoções. O ZIP inclui o índice completo eventos.csv, com evento_id crescente para sincronização incremental. |
| verificacoes | Sinais dos painéis, conciliações, vencimentos em 30/60/90 dias, repetição de objetos, variações e preços. Cada regra é triagem para conferência documental. |
| indicadores | População, servidores, consultas, matrículas e gastos por habitante ou serviço. Ausência de denominador preserva o valor nulo. |
| regiao | Séries por indicador, cobertura, média e posição por valor entre cidades disponíveis. Exclui as séries estruturais que repetiriam o dado mais recente. |
| relatorios | Resumo mensal e maiores variações entre credores presentes nos dois períodos. O TCE pode lançar estornos em competência posterior à data do evento. Os dois totais ficam separados. |

O ZIP contém tabelas CSV (UTF-8, separador ponto e vírgula, listas em JSON), JSONL e o catálogo. No SQLite analítico, consulte `catalogo`, `analise` e `pagina`. Exemplo de consulta local:

```sql
SELECT id, titulo, json_extract(dados, '$.pago') AS pago
FROM analise WHERE tipo='fornecedores' ORDER BY pago DESC LIMIT 20;
```

## Consultas prontas

O SQLite público (esquema 2) é regenerado no deploy e diariamente. Todas as consultas abaixo aceitam o prefixo `/api` para JSON. Listas aceitam `pagina` e `limite` (até 200).

- [Fichas de compras](https://psoltaquarituba.com.br/transparencia/fichas) · filtre por ano da compra, q ou status=acima. Abra `/api/ficha?id=<licitacao_id>` com o identificador de `/api/fichas`. O pagamento vem dos exercícios detalhados disponíveis, inclusive quando posteriores à compra. Confira os vínculos e os aditivos antes de interpretar diferenças. A tabela ficha separa alta e média certeza e usa a tolerância de 1% das conciliações.
- [Pagamentos mensais](https://psoltaquarituba.com.br/transparencia/pagamentos) · ano, orgao (nome exato) e q (fornecedor ou documento). A tabela pagamento_mensal guarda centavos. O total do ano inclui todos os meses observados e a comparação usa a interseção com o ano anterior. A classificação por área vem separada do arquivo anual.
- [Cobertura](https://psoltaquarituba.com.br/transparencia/cobertura) · ibge, fonte, origem, indicador, q ou ausentes=1. A tabela cobertura registra períodos e lacunas internas. Indicadores previstos no inventário sem registro ativo ficam sem valor e sem data. Em fontes eventuais, um mês vazio pode não ter publicações.

## Fontes

| id | O quê | Origem | Quando coleta |
|---|---|---|---|
| `tce_despesas` | Empenhos, liquidações e pagamentos (Prefeitura, Câmara, previdência) | API do TCE-SP | todo dia 05:40 |
| `tce_despesas_detalhe` | Os mesmos eventos de despesa com função, subfunção, programa, ação, elemento, fonte de recurso, modalidade, histórico do empenho e a licitação citada nele | Arquivo anual em massa do TCE-SP (`despesas-AAAA.zip`) | domingo às 02:00 |
| `tce_receitas` | Receitas arrecadadas por mês | API do TCE-SP | todo dia 05:40 |
| `pncp_contratos` | Contratos da Prefeitura | API do PNCP | a cada 3 horas |
| `pncp_licitacoes` | Licitações e compras diretas | API do PNCP | a cada 3 horas |
| `pncp_atas` | Atas de registro de preços | API do PNCP | a cada 3 horas |
| `pncp_aditivos` | Termos aditivos e apostilamentos de contratos | API do PNCP | todo dia 05:40 |
| `pncp_itens` | Itens e preços unitários das compras homologadas | API do PNCP | todo dia 05:40 |
| `prefeitura_diario` | Diário Oficial Eletrônico de Taquarituba (`2020–2026`) | Dados Abertos · Prefeitura | todo dia 05:40 |
| `prefeitura_licitacoes` | Licitações publicadas no portal municipal (`2018–2026`) | Dados Abertos · Prefeitura | todo dia 05:40 |
| `prefeitura_legislacao` | Leis, decretos e portarias municipais (`2020–2026`) | Dados Abertos · Prefeitura | todo dia 05:40 |
| `prefeitura_concursos` | Concursos públicos e processos seletivos (`2014–2026`) | Dados Abertos · Prefeitura | todo dia 05:40 |
| `camara_proposicoes` | Vereadores, pautas, projetos, indicações e requerimentos | Câmara de Taquarituba (HTML) | todo dia 05:40 |
| `itai_diario` | Diário Oficial Eletrônico de Itaí | Dados Abertos · Itaí | histórico, sem coleta automática |
| `itai_licitacoes` | Licitações publicadas no portal de Itaí | Dados Abertos · Itaí | histórico, sem coleta automática |
| `ibge_cidade` | Censo, estimativas populacionais e PIB nominal | IBGE SIDRA | segunda às 04:10 |
| `ibge_ipca` | IPCA mensal e média anual (deflator) | IBGE SIDRA | segunda às 04:10 |
| `ibge_demografia` | Urbano/rural, cor/raça, alfabetização e pirâmide (Censo 2022) | IBGE SIDRA | segunda às 04:10 |
| `ibge_economia` | Empresas/salários (CEMPRE), lavouras (PAM) e pecuária (PPM) | IBGE SIDRA | segunda às 04:10 |
| `tesouro_dca` | Contas anuais desde 2022 | Tesouro Nacional · Siconfi | segunda às 04:10 |
| `tesouro_fiscal` | Limites LRF (RGF) e execução orçamentária (RREO) | Tesouro Nacional · Siconfi | segunda às 04:10 |
| `ibge_esgoto` | Moradores por tipo de esgotamento | IBGE SIDRA | segunda às 04:10 |
| `ibge_domicilios` | Domicílios por abastecimento de água e coleta de lixo | IBGE SIDRA | segunda às 04:10 |
| `prefeitura_cargos` | Servidores e vínculos ativos por cargo (`2023–2026`) | Prefeitura, entidade 001 | segunda às 04:10 |
| `camara_cargos` | Servidores e vínculos ativos da Câmara por cargo | Câmara Municipal (Fiorilli) | segunda às 04:10 |
| `sus_atendimentos` | Consultas e urgências por processamento | SIA/SUS | segunda às 04:10 |
| `sus_cnes` | Estabelecimentos de saúde e unidades SUS | Ministério da Saúde · CNES | segunda às 04:10 |
| `mds_protecao` | CadÚnico, Bolsa Família, BPC e equipamentos SUAS (`2022–2026`) | MDS · SAGI | segunda às 04:10 |
| `inep_escola` | Matrículas, docentes, escolas e Ideb (iniciais, finais, médio) | Inep via IBGE | segunda às 04:10 |
| `fnde_pnae` | Repasses da alimentação escolar (PNAE) por ordem bancária | FNDE / SIMAD | segunda às 04:10 |
| `fnde_pnate` | Repasses do transporte escolar (PNATE) por ordem bancária | FNDE / SIMAD | segunda às 04:10 |
| `tce_obras` | Obras em execução, atrasadas ou paralisadas, com contratada e valor (retrato da data-base) | Painel de Obras · TCE-SP | segunda às 04:10 |
| `transferegov` | Planos de ação de transferências especiais e fundo a fundo, com situação e valores previstos | API do Transferegov | segunda às 04:10 |
| `sinisa_agua` | Abastecimento de água, perdas e desempenho (SINISA) | Ministério das Cidades | dia 8 às 02:20 |
| `sinisa_esgoto` | Rede, tratamento e despesas da prestadora | Ministério das Cidades | dia 8 às 02:20 |
| `sinisa_residuos` | Coleta de resíduos, seletiva e despesas (SINISA) | Ministério das Cidades | dia 8 às 02:20 |
| `sinisa_drenagem` | Drenagem, pavimentação e risco hidrológico (SINISA) | Ministério das Cidades | dia 8 às 02:20 |
| `tce_iegm` | Índice de Efetividade da Gestão Municipal (IEG-M e 7 dimensões), por exercício desde 2014 | Painel IEG-M · TCE-SP | dia 8 às 02:20 |
| `cgu_emendas` | Emendas parlamentares federais pagas | Portal da Transparência · CGU | dia 8 às 02:20 |
| `tse_eleicoes` | Resultado oficial de 2024 para prefeito e vereador: comparecimento e votos por candidato | Resultados · TSE | dia 8 às 02:20 |
| `regiao` | Indicadores comparáveis de população, economia, educação, saúde, saneamento e finanças | Bases nacionais e TCE-SP | quarta às 01:00 |

## Serviços e comparação regional

- [Serviços e gastos](http://127.0.0.1:8430/servicos) e `/api/servicos?ano=2025` trazem a série anual
  e as folhas, meses de saúde e etapas escolares do ano escolhido. Sem ano usam a última DCA.
- [Comparar cidades](http://127.0.0.1:8430/regiao) e `/api/regiao?ano=2025` mantêm os quatro
  municípios no mesmo ano. Os códigos IBGE são 3553807 (Taquarituba), 3521804 (Itaí),
  3515400 (Fartura) e 3553005 (Taguaí). Os dados dos vizinhos ficam na fonte
  `regiao`, com `municipio_ibge` e `origem`. Para cada município, `registros` indica os
  IDs do acervo e `valores_origem` permite conferir os cálculos. Valores ausentes viram null.
  Municípios fora do grupo ficam no histórico e podem ser consultados por ID.
  Para repetir só as consultas do SUS em caso de indisponibilidade do DATASUS,
  use `python -m acervo.coletar --fontes regiao --escopos consultas`.
  Para carregar o grupo após uma troca, use `python -m acervo.coletar --fontes regiao --desde 2022`.
- O [portal de pessoal](https://taquaritubasp3.dcfiorilli.com.br:879/transparencia/versaoJson/DadosAbertos/)
  fornece a listagem mensal. O coletor exclui desligamentos até o fim do mês, distingue ID
  de registro funcional e descarta dados individuais **antes de arquivar**. Não some cargos
  para estimar pessoas distintas. Dois meses encerrados e dezembros desde 2023 na carga
  histórica. Folhas anteriores permanecem no banco. Não há média salarial com a DCA.
- No [TabNet](https://tabnet.datasus.gov.br/cgi/deftohtm.exe?sia/cnv/qasp.def) são quantidades
  aprovadas por local de atendimento. Códigos 0301010064, 0301010072, 0301060061 e 0301060096.
  No comparativo regional só entra 0301010064. Exige lançamentos em todos os meses de
  referência de Taquarituba, sem substituir lacunas por zero. Os seis meses mais recentes
  podem mudar. Pagamentos em atenção básica divididos pelas consultas médicas primárias
  medem escala, sem atribuir custo a uma consulta ou identificar pacientes.
- O [Censo Escolar](https://servicodados.ibge.gov.br/api/v1/pesquisas/13/indicadores) e o
  [Ideb](https://servicodados.ibge.gov.br/api/v1/pesquisas/40/indicadores) usam rede municipal.
  O gasto por matrícula usa somente a subfunção 365 e a soma de creche e pré-escola.
  O Ideb é dos anos iniciais. A subfunção 361 abrange todo o ensino fundamental.
- O [SINISA](https://www.gov.br/cidades/pt-br/acesso-a-informacao/acoes-e-programas/saneamento/sinisa/resultados-sinisa/resultados-sinisa-2025)
  distingue população com rede, parcela tratada do esgoto coletado e despesa da prestadora.
  O extrato municipal arquivado inclui cabeçalhos e SHA-256 do ZIP. A rotina procura
  novas edições no padrão anual do Ministério. Mudanças de formato podem exigir revisão.
- Para a carga inicial execute `python -m acervo.coletar --fontes prefeitura_cargos,inep_escola,sinisa_esgoto,sus_atendimentos,regiao --desde 2022`.
  Reaplique `bash instalar.sh` no servidor para agendar as fontes. Em caso de falha,
  consulte `/atualizacoes` e repita o escopo, por exemplo
  `python -m acervo.coletar --fontes regiao --escopos consultas`.

## Serviços e contas

Abra [/temas](http://127.0.0.1:8430/temas) ou consulte `/api/temas?ano=2025`.
Sem ano, usa a última [DCA disponível](https://apidatalake.tesouro.gov.br/docs/siconfi/).
O coletor revisita os exercícios encerrados desde 2022 e preserva o último resultado
se a declaração ainda não saiu, vier paginada ou faltar uma conta essencial.

- I-E mostra pagamentos por função e subfunções selecionadas. I-D mostra pessoal
  e encargos por natureza. Há sobreposição. As participações usam o total pago,
  sem calcular limites legais. Os dados não identificam servidores individuais.
- I-C compara transferências correntes brutas da União com a receita bruta.
  Repasse de capital e dedução do Fundeb aparecem à parte. SUS e FNDE são
  repasses recebidos, sem inferir qual despesa financiaram.
- `/api/painel` agrupa alíneas do TCE 171, 171151 (FPM), 1713 (SUS) e 1714 (FNDE).
  `repasses_correntes` separa entradas, negativos e líquido por mês.
  Com 12 meses de repasses, o painel temático compara entradas positivas com a DCA.
  Diferenças podem refletir estornos e critérios de registro.
- [Censo 9397](https://sidra.ibge.gov.br/tabela/9397) usa o último ano censitário
  disponível mesmo quando o exercício fiscal é outro. A base 46292 é o total
  de moradores em domicílios particulares permanentes ocupados. A categoria
  46290 inclui 72110 e 72111. Rede pluvial está incluída.
- Em ambas as fontes use `medida` e `unidade`. O campo `valor` fica nulo para
  impedir somas de subtotais com lançamentos. `registro` aponta para
  `/api/registros/<id>`. Ausência de informação não significa zero.

## Cidade em números

Abra [/painel](http://127.0.0.1:8430/painel) ou consulte `/api/painel?ano=2026`.
O ano padrão é o mais recente com dados do TCE ou IBGE. O painel consulta o SQLite
local em uma única transação, sem rede ou agente. A coleta semanal revisita as séries
inteiras mesmo com `--desde`. O histórico é pequeno e pode receber revisões.

- [Censo](https://sidra.ibge.gov.br/tabela/4709), [estimativas](https://sidra.ibge.gov.br/tabela/6579)
  e [PIB](https://sidra.ibge.gov.br/tabela/5938) usam o município 3553807.
  O campo `medida` contém pessoas ou reais (mil reais × 1.000). O campo `valor`
  fica nulo para evitar somas com transações. A data 01/01 representa o ano.
- `totais` inclui somente `meses_comuns`, com receitas após deduções e pagamentos
  do TCE. Para conferir um mês use
  `/api/registros?fonte=tce_despesas&escopo=2026-01&evento=Valor+Pago`.
  Não some etapas da despesa. Pode haver repasses entre órgãos.
- `comparacao_nominal` usa a interseção de meses válidos nos dois anos.
  Variação percentual exige base positiva. Ausências geram null.
  O cálculo por habitante usa a população do ano escolhido, sem interpolação.
- Para atualizar uma instalação existente, rode `bash instalar.sh` no servidor
  e `python3 -m acervo.coletar --fontes ibge_cidade,ibge_esgoto,tesouro_dca` para antecipar a coleta semanal.
  Testes locais com `python -m unittest`.

Para incluir uma fonte nova, crie uma classe em `acervo/fontes.py` com `escopos_padrao`, `baixar` e `limpar`, e registre em `FONTES`.
No deploy seguinte o `instalar.sh` roda `coletar.sh --novas --pendentes --desde 2021`: faz a carga histórica só das
fontes que ainda não têm nenhuma coleta concluída e repete os períodos que falharam ao baixar e não foram recuperados
depois (até 3 tentativas no total por período). Sem nada a fazer, o comando sai na hora.
A decisão é por fonte. Quando uma fonte que já existe ganha séries ou anos novos, a carga é manual. Depois desta
versão, num banco que já tinha `tce_iegm` ou `regiao`, rode `./coletar.sh --fontes tce_iegm,ibge_economia,regiao --desde 2021`.

Cuidados que valem para todas as fontes:

- Os horários da tabela são os do relógio do servidor.
- Quando a origem responde 429 (limite de pedidos), a coleta espera o `Retry-After` (até 2 minutos) antes de tentar
  de novo. Se uma origem esgota as tentativas com 429 ou 503, os pedidos seguintes a ela naquela fonte fazem uma
  tentativa só, até ela voltar a responder, para não segurar a trava de coleta. A coleta fica como `parcial` e os períodos que faltaram são
  repetidos por `./coletar.sh --pendentes` (o deploy já chama) ou à mão, por exemplo
  `./coletar.sh --fontes pncp_licitacoes --escopos 2024`.
- `pncp_itens` busca os itens das licitações que já estão no banco. Se um ano de `pncp_licitacoes` falhou e foi
  recuperado depois, rode `./coletar.sh --fontes pncp_itens --desde <ano>`, que refaz os itens de `<ano>` até hoje
  (a fonte começa em 2023).
- Os portais municipais trazem datas digitadas com erro (`0000-00-00`, ano 1019, ano 2202). A data do registro só aceita
  dia que existe, de 1900 até o fim do ano seguinte. Se houver outra data válida no item ela é usada, senão o registro
  fica sem data. O valor recusado fica em `data_invalida_na_origem`. Nada é corrigido por suposição.
- O IEG-M vem da consulta que o painel do TCE-SP usa para exportar as faixas, uma por exercício avaliado.
  O mapa da página inicial do painel está parado no exercício 2020 e não é mais usado. O `link` de cada registro
  é a consulta do exercício, que traz todos os municípios.
- O CEMPRE tem duas séries em `ibge_economia`: `cempre_*` (tabela 1685, até 2021) e `cempre_2022_*` (tabela 9509,
  de 2022 em diante). O IBGE mudou a metodologia e os números não se emendam.
- A rotina regional usa apenas séries para comparação. O perfil econômico inclui o valor das lavouras por habitante (PAM) e o pessoal ocupado por mil habitantes (CEMPRE desde 2022). Os municípios são vizinhos geográficos e a semelhança deve ser avaliada por indicador.
  Só entram exercícios de 2022 em diante, como nas demais séries regionais. Ficam de fora o CEMPRE antigo e a
  lista de equipamentos do SUAS. Todo registro regional tem `valor` nulo para não entrar em somas. Quando a origem
  traz reais, o número fica em `valor_origem` e em `medida`.

## Como o histórico é auditável

- Nada é apagado. Cada versão de um item é guardada pelo SHA-256 do JSON canônico.
- Toda coleta vira uma linha em `execucoes`, com o que entrou, mudou, sumiu ou voltou na origem.
- A resposta bruta de cada fonte fica em `dados/brutos/AAAA/MM/DD/` (gzip), com o SHA-256 anotado.
- Cada coleta tem um selo que inclui o selo da anterior (cadeia). Editar o passado quebra a cadeia.
- Conferir: `python3 -m acervo.coletar --verificar` ou abrir `/api/auditoria/verificar`. O cron confere todo domingo.
  A conferência refaz, item por item, o estado atual a partir dos eventos: o ponteiro de `registros` precisa ser o
  último `hash_depois`, a primeira versão precisa ser `novo`, cada `hash_antes` precisa casar com a versão anterior e as
  colunas `data`, `valor`, `orgao`, `pessoa` e `titulo` precisam bater com o JSON guardado. Mudar a tabela `registros`
  à mão aparece como problema, mesmo com a cadeia de selos intacta.
- Limite: a cadeia prova que o histórico não foi editado depois de selado, mas não prova sozinha que ninguém
  recalculou tudo. Para isso, guarde fora do servidor o selo de `/api/auditoria/selo` (último hash) de tempos em tempos
  e compare depois. A resposta do `/api/auditoria/verificar` fica guardada por 10 minutos (`verificado_em`); pedido que chega
  enquanto uma verificação roda leva o último resultado (`em_andamento: true`) ou 503, sem ocupar o site.
- Proteção contra coleta incompleta: antes de gravar, `conferir()` compara a resposta com os itens ativos do mesmo
  período. Se 50% ou mais dos itens ativos (com pelo menos 2) não vieram, o período inteiro não é gravado e a coleta
  fica como `alerta`. Resposta vazia nunca remove nada, nem com `--forcar`.

### Dados pessoais

CPF de pessoa física aparece nas origens (carimbos de assinatura digital, MEI com o CPF no nome). A partir desta versão
(`acervo/privacidade.py`):

- a coleta grava o item já com o CPF mascarado (`***.456.789-**`): CPF com pontuação sempre, 11 dígitos soltos só se
  os dígitos verificadores fecham (para não estragar números de processo e afins);
- o site, a API JSON e o CSV mascaram de novo na saída, então versões antigas guardadas também saem mascaradas;
- busca por CPF é recusada (400);
- links da origem (`link`, `sistema_origem`, `painel`) não são alterados.

As versões antigas com CPF ficam no banco e nos brutos, porque apagá-las quebraria a cadeia. Ver o `TODO.md`.

## Quando uma origem muda ou quebra

A regra é uma só: coleta ruim não substitui coleta boa. O site segue mostrando a última coleta boa e avisa.

- Origem fora do ar ou erro ao ler: a coleta fica como `erro` ou `parcial`, nada é alterado, e `--pendentes` repete o período no próximo deploy.
- Origem que mudou de formato (site redesenhado, coluna renomeada) e o script passa a ler lixo sem dar erro:
  `conferir()` em `acervo/coletar.py` compara o que veio com o que o acervo já tem do mesmo período. Se mais da metade
  dos itens conhecidos voltou sem um campo que antes vinha preenchido, ou se mais da metade sumiu e outros apareceram
  no lugar (a chave mudou), o período inteiro não é gravado e a coleta fica como `alerta`. Vale para as 37 fontes.
- O arquivo bruto da coleta recusada fica em `dados/brutos/` para ver o que a origem mandou.
- Depois de consertar o script, o deploy repete o período sozinho (`--pendentes`). Se a mudança na origem for legítima
  (ela deixou mesmo de publicar o campo), ou se o próprio script passou a gravar o item de outro jeito, grave à mão:
  `./coletar.sh --fontes <id> --escopos <período> --forcar`.
- Onde ver: o topo de `/atualizacoes` lista as fontes com falha, recusa ou atraso; a página de cada coleção avisa quando
  os dados são de uma coleta anterior; `/api/saude` traz o mesmo em JSON para monitorar. O prazo de atraso de cada
  fonte sai das linhas de agendamento do `instalar.sh` (3 dias para agenda diária, 10 para semanal, 40 para mensal).
- Limite conhecido: período novo, sem nada no acervo para comparar, não tem como ser conferido.
- `--forcar` pula toda a conferência do período (campos, chave e remoção em massa). Use só depois de olhar o bruto.
- Fontes PNCP conferem `totalRegistros` com o que foi lido nas páginas. Item repetido igual é descartado; repetido
  com conteúdo diferente derruba a coleta (erro), em vez de virar `#2` e somar em dobro.
- Códigos de saída do `coletar`: `0` tudo certo (ou nada a fazer), `1` todas as fontes falharam, `2` parcial,
  `75` outra coleta já está rodando (trava ocupada).
- Prazo: coleta de rotina tem `--prazo 120` (minutos) por padrão. Passado o prazo, os períodos que faltam ficam
  pendentes como "não tentado: prazo da fonte esgotado" e não contam como tentativa falha. `--desde`, `--escopos`,
  `--novas` e `--pendentes` não têm prazo, a não ser que `--prazo` seja passado.

A busca geral (`/busca` e `/api/registros` sem `fonte`) traz só Taquarituba. As coleções das cidades vizinhas
ficam separadas. A fonte `regiao` alimenta a comparação semanal. As coleções `itai_diario` e `itai_licitacoes` são históricas, fora do cron, da carga automática e do monitoramento de fontes ativas.

Tipo de dado novo dentro da fonte `regiao` também ganha carga histórica sozinho no deploy: `--novas` olha quais
tipos nunca foram coletados e pede só os períodos deles.

## Site e API

Em `/regiao`, a tabela principal mostra Taquarituba e os dois perfis mais próximos entre Itaí, Fartura e Taguaí. A tabela completa e a lista `municipios` da API preservam os quatro municípios. O campo `referencias` contém as bases, os valores e as distâncias. Sem cobertura comum, o painel exibe todos.

Porte, infraestrutura e economia têm pesos iguais. População, produção das lavouras por habitante e pessoal ocupado por mil habitantes usam diferença absoluta dividida pelo maior valor do par (zero para dois zeros). A economia usa a média dos dois últimos. A infraestrutura usa a média das diferenças de cobertura de água, esgoto e lixo em pontos percentuais dividida por 100. O cálculo usa o ano completo mais recente em comum para população, PAM e CEMPRE e a edição comum mais recente do Censo. É uma descrição da semelhança municipal, sem avaliação de desempenho.

Público em https://psoltaquarituba.com.br/transparencia (Cloudflare Tunnel até a porta 8430 do servidor).

- Site: `/`, `/painel`, `/temas`, `/servicos`, `/compras`, `/regiao`, `/busca`, `/fonte/<id>`, `/registro/<id>`, `/atualizacoes`, `/sobre`
- API: `/api`, `/api/painel`, `/api/temas`, `/api/servicos`, `/api/compras`, `/api/regiao`, `/api/fontes`, `/api/registros`, `/api/registros/<id>`, `/api/resumo`, `/api/execucoes`, `/api/saude`, `/api/auditoria/verificar`, `/api/auditoria/selo`
- Para agentes: `/llms.txt` explica tudo em texto curto (fontes, endpoints, par página/API e link deste repositório).
  A página inicial tem a seção "Para agentes de IA e programas" e um JSON-LD `DataCatalog` com as coleções que têm dados.
  `/robots.txt` e `/sitemap.xml` apontam os mesmos caminhos.
- Gráficos: colunas em SVG desenhadas pelo servidor a cada pedido, direto do banco (`acervo/graficos.py`), sem
  JavaScript nem imagem guardada. A coleta de rotina grava, a próxima visita já vê o gráfico novo. Estão em `/painel`
  (ano a ano e mês a mês), `/servicos`, `/compras` e em toda `/fonte/<id>` (itens por ano, seguindo os filtros).
  Lacuna não vira zero: mês ou ano sem dado válido fica sem coluna, e ano incompleto fica fora da série anual.
- Tela larga: o conteúdo vai até 1360 px, com coleções e seções de texto em duas colunas e gráficos lado a lado da
  tabela. Abaixo de 1100 px volta a uma coluna, e no celular os gráficos rolam na horizontal.
- Imagens: bandeira (ícone do navegador e cabeçalho) e foto da cidade na página inicial ficam em `acervo/estatico/`
  e são servidas em `/favicon.ico` e `/estatico/<arquivo>`, só os nomes da lista `ESTATICOS`. Origem e licença de
  cada uma estão em `IMAGENS` e aparecem em `/sobre` (a foto é CC BY 2.5 e exige o crédito).
- O menu, o guia da página inicial, o `/llms.txt`, o `/api` e o sitemap saem da lista `GUIA` em `acervo/servidor.py`.
  As coleções da página inicial são agrupadas por assunto em `GRUPOS`. Fonte nova sem grupo aparece em "Outras".

### Regras das somas

- Soma só sai quando os valores são do mesmo tipo. Sem `fonte`, `/api/registros` e `/api/resumo` não somam.
- `tce_despesas` só soma com `evento` (Empenhado, Valor Liquidado, Valor Pago, Anulação, Reforço não se somam entre si)
  ou com `agrupar=evento`. `pncp_licitacoes` e `pncp_itens` não somam (estimado e homologado misturados).
- Quando a soma não sai, `soma_valor` fica `null` e `soma_aviso` diz o porquê. Itens sem valor não viram zero:
  `valores_ausentes` conta quantos e `soma_parcial` avisa que o total é só dos conhecidos.
- `/api/compras`: "pago pela Prefeitura" usa só o órgão Prefeitura do TCE (Câmara e Caixa de Aposentadoria vêm à parte
  em `pago_tce_outros_orgaos`); aditivos contam pelo ano do termo; itens comparam o homologado da licitação com a soma
  dos itens e avisam quando não fecha.
- Filtros inválidos (`valor_min=abc`, data em formato desconhecido) dão 400 em vez de comparar texto.
- `/api/registros/<id>` traz `citacao` (como citar) e `relacionados` (outros eventos do mesmo empenho no TCE).

### Limites de uso

No máximo 8 pedidos ao mesmo tempo (os demais esperam 15 s e recebem 503), consulta cortada em 30 s (503), busca com
até 200 caracteres e 10 termos, página até 20000. As respostas têm CSP sem script, `nosniff` e `Referrer-Policy`.

## Banco público, gasto por área e SQL

A pergunta "quanto se gastou com merenda em 2025, com quem e por qual licitação" precisava de 25 chamadas e de
um download de 2 GB. Agora sai em uma: `/api/gastos?ano=2025&subfuncao=12.306`.

- **Arquivo anual do TCE (`acervo/tce_detalhe.py`).** O `despesas-AAAA.zip` (cerca de 2 GB, todos os municípios)
  é lido enquanto chega: a resposta passa direto pelo descompactador, só as linhas de Taquarituba ficam (uns 35 MB
  por ano, guardados como bruto) e no fim o CRC-32 e o tamanho são conferidos com o diretório central do zip.
  Download truncado ou corrompido vira erro, nunca coleta pela metade. A chave é o `id_despesa_detalhe` do TCE.
  O TCE só publica o arquivo de um ano depois que ele acaba (e segue corrigindo): a rotina de domingo pega o último
  ano fechado, e o ano corrente quando o arquivo aparecer. A carga automática traz os dois últimos anos fechados
  (cada ano ocupa uns 175 MB de memória até gravar); os anteriores vêm um por vez:
  `./coletar.sh --fontes tce_despesas_detalhe --escopos 2023`.
  O código da subfunção sai da tabela da Portaria 42/1999 pelo nome (o arquivo só traz o nome); nome que não está
  na tabela fica sem código. Duas grafias erradas do próprio TCE ("SERVIÇOS URBNOS", "ADOSLESCENTE") estão mapeadas.
- **Licitação citada no histórico.** O histórico dos empenhos traz, num formato regular, a licitação de origem
  (`Licitacao de Registro de Precos: 000009/24 - Ano Mod.: 2024 - Modalidade: PREGAO ELETRONICO - No Mod.: 5`).
  Em 2025, 35% dos eventos citam uma licitação. Com o PNCP, a ligação é de certeza alta quando modalidade, número e
  processo apontam a mesma compra, e média quando só um deles bate; sem PNCP, a licitação entra como
  `historico_tce`. "Ano Mod." sozinho (descrição de veículo) não conta.
- **Banco público (`acervo/publico.py`, `publicar.sh`).** Um SQLite à parte, refeito todo dia às 07:30 a partir do
  estado atual do acervo, com CPF mascarado: `despesa_evento`, `empenho`, `fornecedor`, `licitacao`, `contrato`,
  `ata` (com os vencedores tirados dos itens), `aditivo`, `item`, `documento` (Diário com números normalizados e
  busca FTS5), `receita`, `dca`, `repasse`, `ligacao` (com método e certeza), `conciliacao` e `alerta`. A tabela
  `meta` guarda a coleta e o selo usados. O arquivo novo substitui o antigo de uma vez.
- **Conciliações.** TCE x DCA por função e subfunção, sem as despesas intraorçamentárias (elemento com modalidade
  91): em 2025 as 14 funções e os totais batem ao centavo. As subfunções que a DCA não lista (a 12.306, por
  exemplo) são comparadas com a linha "Demais Subfunções". A merenda paga aparece ao lado do repasse do PNAE
  (informativo: não é para bater). Pago ligado a cada licitação x homologado no PNCP.
- **Alertas, cada um com a regra, o que prova e o que não prova:** licitação sem resultado há mais de 90 dias
  (todos os itens Em andamento no PNCP), pagamento com base em licitação de 4 ou mais anos antes, empenho depois do
  fim da única ata da compra (um alerta por ata e ano), fornecedor PJ com R$ 50 mil ou mais no ano sem licitação no
  histórico nem contrato ou item no PNCP, e dispensa emergencial do mesmo fornecedor de um contrato que venceu até
  180 dias antes. Alerta não é acusação.
- **Site e API.** `/dados` (página com download, perguntas prontas, formulário SQL que funciona sem JavaScript,
  conferências, alertas e dicionário), `/api/gastos`, `/api/sql?q=SELECT ...` (só SELECT, sem PRAGMA nem ATTACH,
  `randomblob` bloqueado, até 5000 linhas, 10 s e 2 consultas ao mesmo tempo), `/api/dados` (dicionário e exemplos),
  `/api/conciliacoes`, `/api/alertas` e o download `/dados/acervo-publico.sqlite` (ou `.gz`), que tem limite
  próprio de 2 downloads ao mesmo tempo e não ocupa as vagas das páginas.
  O servidor aceita `HEAD` sem reservar vaga de transferência. Para retomar um download, envie uma faixa
  `Range: bytes=N-` e o `ETag` da resposta original em `If-Range`. Só acrescente os bytes ao arquivo se receber
  HTTP 206 com o início esperado em `Content-Range`. HTTP 200 traz o arquivo inteiro e substitui a cópia parcial.
  Confira o SHA-256 final em `/api/dados`.
- **Outros ajustes:** `/api/resumo` devolve `total_grupos`, `truncado` e `aviso_limite`; a busca acha 83/2021,
  083/2021 e 83/21 como o mesmo número (as coletas gravam `#83/2021#` na busca; para os itens antigos, rode
  `python3 -m acervo.manutencao --aplicar-busca`); `pncp_itens` guarda a situação de cada item; a DCA guarda
  todas as linhas pagas do anexo I-E; o `llms.txt` traz receitas prontas e o formato exato das respostas.

Gerar à mão: `./publicar.sh` (ou `python3 -m acervo.publico`). Log em `dados/logs/publico.log`.

## Deploy

O código vive em https://github.com/PSOL-Taquarituba/transparencia, e o servidor tem um clone em `~/transparencia`.
O deploy é automático: a cada 5 minutos o servidor roda `atualizar.sh`, que confere o GitHub e,
se houver commit novo, faz `git pull --ff-only` e `instalar.sh`. Basta dar `git push` no PC.

- Se o site não subir com o código novo, ele volta sozinho para a versão anterior e não tenta de novo
  aquele commit: corrija e envie um commit novo.
- Se alguém editou arquivos direto no servidor, ele não apaga nada: para, cria `dados/.deploy_bloqueado` e avisa no log
  uma vez por commit. Quando o clone volta a ficar limpo, a marca some sozinha.
- Depois de subir, `instalar.sh` roda `python3 -m acervo.checar_site` (página inicial, `/api`, `/api/painel`,
  `/api/saude`). Se falhar, o deploy conta como falho e volta para a versão anterior. `servidor.sh` (cron) usa
  `checar_site --vivo` para reiniciar o site travado, não só o processo morto.
- Log: `tail -f ~/transparencia/dados/logs/deploy.log`

Para não esperar os 5 minutos:

```powershell
ssh leloana@192.168.15.200 "~/transparencia/atualizar.sh; tail -5 ~/transparencia/dados/logs/deploy.log"
```

Os dados em `~/transparencia/dados/` ficam fora do Git e não são tocados. Não use `scp` por cima do clone:
mistura o código com o do Windows e deixa o Git do servidor sujo.

## No servidor

```bash
tail -f ~/transparencia/dados/logs/coleta.log      # acompanhar coletas
~/transparencia/coletar.sh --fontes tce_despesas    # coletar agora
cd ~/transparencia && python3 -m acervo.coletar --verificar
cd ~/transparencia && python3 -m acervo.manutencao       # diagnóstico só de leitura (CPF, remoções, datas, itens)
```

`acervo.manutencao` não muda nada. A única opção que grava é `--aplicar-busca`, que reescreve a coluna `busca`
(índice de pesquisa, fora dos selos) já com o CPF mascarado. Faça cópia do banco antes.

## Testar no Windows

`python -B -W error -m unittest` roda os testes (147, um deles só no Linux). `test_dados.py` cobre o arquivo anual do TCE, o banco público, `/api/gastos`, `/api/sql` e `/dados`. `test_reviews.py` cobre as correções das
revisões de 16/12/2026 (ver `IMPLEMENTACAO-REVIEWS.md`), inclusive o site de ponta a ponta num banco temporário.

```powershell
$env:ACERVO_DADOS = "$env:TEMP\acervo"; python -B -m acervo.coletar --fontes pncp_contratos; python -B -m acervo.servidor --host 127.0.0.1
```
