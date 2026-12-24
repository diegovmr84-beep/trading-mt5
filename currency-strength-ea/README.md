# Currency Strength EA — Fase 1: coleta de dados e levantamento de spread

Projeto 4 do portfólio, independente do EA de índices. Ver `docs/estudo-previo-currency-strength.md`
e `docs/currency-strength-prompt.md` para o design completo e o plano de fases. Este diretório
implementa a **Fase 1**.

## Arquitetura: duas fontes de dado, propositalmente separadas

| Dado | Fonte | Por quê |
|---|---|---|
| Histórico de candles M5 (2020+, 28 pares) | **Dukascopy** (tick history público) | A conta MT5 Trial disponível só tem histórico M5 a partir de ~2025-05 (limitação da própria conta demo, não do código — ver `reports/fase1_relatorio.md`). Dukascopy é usado só para reconstruir a série de preço; não precisa ser da mesma corretora que vai executar. |
| Spread real por par/sessão | **MT5/Exness ao vivo** | Não pode vir de outra fonte — o estudo (Seção 6) exige o spread real da corretora que vai operar, não uma estimativa ou o dado de outra corretora. |

Nenhum dos dois caminhos usa número inventado como se fosse dado de mercado — isso violaria o
princípio central do estudo prévio.

## Estado da coleta

- **Histórico M5 dos 8 majors: COMPLETO** — 2020-01-01 → 2026-09, ~3,99 milhões de candles,
  verificado (sanidade de preço, gaps = só feriado). Ver `reports/fase1_relatorio.md`.
- **Spread ao vivo: em andamento** — `spread_sampler.py` rodando contra a Exness-MT5Trial11 desde
  2026-09-03, meta de 2-3 semanas.
- **20 pares cruzados não-major: sem histórico ainda** — decisão de escopo (majors primeiro).
- **MT5 só roda em Windows** com o terminal instalado e logado; o download via Dukascopy
  (`download_history_dukascopy.py`) roda em qualquer SO com internet normal.
- **Sempre rode `scripts/dukascopy_smoke_test.py` numa hora/par conhecido antes de um backfill
  novo** (ex: ao baixar os pares cruzados) e confira que os preços saem plausíveis.

## Estrutura

```
currency-strength-ea/
├── config.py                          # universo de moedas/pares, período, paths — sem credenciais
├── src/
│   ├── pairs.py                        # gera os 28 pares cruzados (convenção base/quote de mercado)
│   ├── sessions.py                     # classifica timestamp UTC em sessão (Tóquio/Londres/NY/overlap)
│   ├── db.py                           # schema SQLite + upserts
│   ├── gaps.py                         # detecção de gaps de dado, compartilhada pelos dois downloaders
│   ├── mt5_connector.py                # wrapper de conexão MT5 (import lazy do pacote MetaTrader5)
│   └── dukascopy.py                    # decodificação do tick history .bi5 da Dukascopy + resample p/ M5
├── scripts/
│   ├── list_symbols.py                 # diagnóstico: descobre o sufixo de símbolo da conta MT5
│   ├── download_history.py             # baixa candles M5 via MT5 (limitado pela profundidade da conta)
│   ├── download_history_dukascopy.py   # baixa candles M5 via Dukascopy (não depende de MT5/Windows)
│   ├── dukascopy_smoke_test.py         # valida o parsing Dukascopy com UM arquivo real antes do backfill
│   ├── spread_sampler.py               # amostra spread bid/ask AO VIVO continuamente (via MT5)
│   ├── spread_sampler_supervisor.py    # roda o sampler e o reinicia (backoff exp) se o terminal MT5 pendurar
│   └── spread_report.py                # agrega as amostras em relatório CSV/Markdown por par/sessão
├── tests/                               # testes de lógica pura (não dependem de MT5/Windows nem de rede)
├── reports/                             # relatórios gerados (dados reais são gitignored, só o .md fica)
└── data/                                # SQLite gerado localmente (gitignored)
```

## Como rodar

### Histórico de candles (via Dukascopy — qualquer SO com internet normal, não precisa de MT5)

1. Instalar dependências: `pip install -r requirements.txt`
2. Validar o parsing com um arquivo real antes de tudo:
   ```
   python -m scripts.dukascopy_smoke_test --pair EURUSD --date 2024-06-04 --hour 10
   ```
   Confira que os preços impressos são plausíveis (EURUSD ~1.0-1.2, não 0.0001 nem 100000) antes
   de seguir.
3. Rodar o backfill completo (demora — ver aviso de volume no topo do script; é resumível,
   pode interromper e rodar de novo):
   ```
   python -m scripts.download_history_dukascopy
   ```

### Spread real e (opcionalmente) histórico via MT5 (precisa de Windows + terminal Exness logado)

1. **Modo padrão: anexar ao terminal já aberto.** Deixe o terminal MT5 da Exness aberto e logado
   na conta desejada — o `mt5_connector` anexa à sessão existente, nenhuma credencial passa pelo
   código. (Alternativa para automação: definir `MT5_LOGIN`/`MT5_PASSWORD`/`MT5_SERVER` no
   ambiente, nunca em arquivo versionado.)
   Se a Exness expuser os símbolos com sufixo (ex: `EURUSDm`), defina `MT5_SYMBOL_SUFFIX`
   — descoberto rodando, não adivinhando: `python -m scripts.list_symbols`.
2. Rodar a amostragem de spread ao vivo por 2-3 semanas corridas, **via supervisor** (reinicia o
   sampler se o terminal MT5 pendurar, com backoff exponencial):
   ```
   set MT5_SYMBOL_SUFFIX=m
   python -m scripts.spread_sampler_supervisor
   ```
   (`python -m scripts.spread_sampler` roda o sampler direto, sem a proteção do supervisor.)
3. Gerar o relatório de spread por par/sessão a qualquer momento para ver o progresso
   (pares/sessões com menos de `--min-samples` amostras aparecem como "DADO INSUFICIENTE", nunca
   com um número estimado):
   ```
   python -m scripts.spread_report --min-samples 200
   ```
4. `download_history.py` (via MT5) continua disponível, mas está limitado pela profundidade de
   histórico M5 que a conta permitir — ver `reports/fase1_relatorio.md`.

### Testes (não precisam de MT5, Windows nem rede)

```
pytest tests/ -v
```

## Dashboard ao vivo para scalping (`scripts/live_dashboard.py`)

Painel pessoal, local, atualizado a cada ~2 s, para scalps curtos em **ouro, prata, Brent, BTC, ETH,
USTEC, US500, US30, JP225 e HK50** (tudo em tempo real na fonte pública), com o **DXY** (índice do
dólar) como termômetro. Fora da lista padrão, mas disponíveis com `--assets`: os pares EURUSD, GBPUSD
e USDJPY (continuam sendo baixados em segundo plano para calcular o DXY), AUDUSD, USDCAD e USDCHF
(spread alto) e o CHINA50 (~15 min de atraso na fonte pública). Exemplo:
`--assets XAUUSD,BTCUSD,DXY,USTEC,CHINA50`. Não dá ordem de compra/venda: a coluna "Viés"
resume o que as outras colunas mostram, cada uma pesada pelo quanto acertou no histórico recente
do próprio ativo, e nada disso foi validado como edge (ver veredicto da Fase 4). Mostra o estado do
mercado, o estado da sua conta no dia e registra o snapshot quando você entra num trade, para medir
depois o que funciona.

### Fontes de dado

| Fonte | Ativos | Conta | Requisito |
|---|---|---|---|
| `--source public` | ouro, prata, BTC, ETH, WTI (OKX, negócios reais), moedas e Brent (Yahoo), índices USTEC/US500 (OKX, aproximados) e US30 (Yahoo, atrasado) | **não lê** | nada: sem conta e sem chave; spread **estimado** |
| `--source exness` | metais, Brent, cripto, moedas (**sem índices**) | saldo, posições, trades do dia, períodos de margem alta (HMR) | chave da Exness Trader API com escopo **Trading** |
| `--source mt5` | todos, inclusive USTEC/US30/US500/JP225 via `--assets` | saldo, posições, trades do dia | MetaTrader 5 de desktop aberto no Windows |
| `--source demo` / `--demo` | todos, **sintético** | conta fictícia | nada; faixa amarela "DEMO" o tempo todo |

O padrão (`--source auto`) usa a Exness quando as variáveis `EXNESS_*` existem e a fonte pública
quando não existem. A fonte pública traz o preço do mercado, próximo mas não igual ao da Exness (ouro e
prata vêm dos perpétuos da OKX, que podem ter um pequeno ágio sobre o spot), usa o spread típico da
conta Standard da Exness (corrija com `--spreads EURUSD=0.9,XAUUSD=0.25`, em pips nas moedas) e não
mostra a conta. As moedas do Yahoo atualizam a cada ~20 s e não têm volume; o Brent (futuro BZ=F)
pode ter alguns minutos de atraso.

**Índices na fonte pública.** Nenhuma fonte gratuita entrega o índice em tempo real, então:
- **USTEC** = perpétuo do ETF QQQ na OKX × (Nasdaq 100 ÷ QQQ, ≈ 41), e **US500** = perpétuo do SPY ×
  (S&P 500 ÷ SPY, ≈ 10). A razão é recalculada com os fechamentos diários. Tempo real, com fluxo real
  de agressão; movimentos, ATR e níveis valem, mas o preço pode diferir alguns pontos da Exness.
  (Cuidado: o perpétuo `SPX` da OKX é uma criptomoeda, não o S&P 500.)
- **US30** = futuro mini Dow (YM) da CME pela Yahoo: preço do futuro (pequeno ágio sobre o índice) e
  cotação **atrasada**. Bom para contexto e estudos, não para timing de entrada.
- Fora do horário da CME (sexta 17:00 a domingo 18:00 de NY e a pausa diária das 17:00) os candles
  são descartados e a cotação fica parada, como na corretora.
- Para os índices com o preço exato da Exness, use `--source mt5` no Windows.

A documentação da Exness Trader API diz que market data e trading **não cobrem índices nem ações**.
Só contas elegíveis e verificadas conseguem criar chave com escopo Trading; se o Key Management só
oferecer Parceria, use a fonte pública e peça a liberação ao suporte da Exness.
O "Exness Terminal" do navegador não expõe dados para programas.

Para BTC e ETH o painel busca, além da corretora, o fluxo **real** da OKX (perpétuos USDT, API
pública, sem chave): agressão compradora/vendedora, lotes grandes, CVD de 30 min, volume financeiro
relativo, funding, open interest, desequilíbrio do book e razão long/short. Desligue com `--no-okx`.

### Configurar a chave da Exness (uma vez)

1. Personal Area da Exness → **Key Management** → criar nova chave.
2. Escopo **Trading → Read-only** (nada de Full access nem Transfers). Marque a conta que o painel
   vai ler. Se o formulário pedir, defina validade e IPs permitidos.
3. Na criação, deixe a Exness gerar o par de chaves. Ela mostra o **identificador da API key** e a
   **chave privada** (128 caracteres hex) **uma vez**: salve a privada num arquivo, por exemplo
   `C:\Users\voce\exness\exness_key.txt`, fora desta pasta do projeto. Restrinja o acesso à pasta.
4. Copie o host do **widget DNS** do Key Management (é o Gateway da Trader API) e anote o número da
   conta.
5. No PowerShell, grave as variáveis no seu usuário do Windows (valem para terminais novos):

```
setx EXNESS_API_KEY "identificador-da-api-key"
setx EXNESS_PRIVATE_KEY_FILE "C:\Users\voce\exness\exness_key.txt"
setx EXNESS_GATEWAY "host-do-widget-DNS"
setx EXNESS_ACCOUNT_ID "numero-da-conta"
```

   No **Mac** (Terminal, zsh), ponha as mesmas variáveis no fim do `~/.zshrc` e proteja o arquivo
   da chave:

```
mkdir -p ~/.exness && chmod 700 ~/.exness          # salve a chave em ~/.exness/exness_key.txt
chmod 600 ~/.exness/exness_key.txt
cat >> ~/.zshrc <<'FIM'
export EXNESS_API_KEY="identificador-da-api-key"
export EXNESS_PRIVATE_KEY_FILE="$HOME/.exness/exness_key.txt"
export EXNESS_GATEWAY="host-do-widget-DNS"
export EXNESS_ACCOUNT_ID="numero-da-conta"
FIM
```

6. Abra um terminal novo e teste: `python -m scripts.exness_check`. Ele mostra Access Point, saldo
   e o nome de cada ativo na conta, sem imprimir a chave.

Nunca coloque a chave privada no código, num commit, num print ou num chat. Se ela vazar, revogue no
Key Management e crie outra.

### Rodar

```
pip install -r requirements.txt
python -m scripts.live_dashboard --daily-loss 50 --max-trades 10
```

No Mac há atalhos: `bash mac/instalar.sh` (uma vez: ambiente, pacotes e, opcionalmente, a Exness), `bash mac/abrir_painel.sh` (usa a Exness se ela responder, senão a fonte pública, e abre o navegador) e `bash mac/atualizar.sh` (baixa a versão nova sem apagar o ambiente nem o diário). Sem os atalhos: use Python 3.10 ou mais novo (instalador do python.org) num ambiente virtual:
`python3 -m venv .venv && source .venv/bin/activate`, e então os comandos acima. O pacote
MetaTrader5 só é instalado no Windows.

Abra `http://127.0.0.1:8765`. Outras opções: `--assets` (lista; ex.: `--assets XAUUSD,EURUSD,BTCUSD`),
`--daily-loss` (limite de perda do dia em dinheiro: a tela fica vermelha ao atingir),
`--max-trades`, `--account-day-tz` (padrão BRT: o "dia" da conta começa à 00:00 de Brasília),
`--source mt5` (com `--assets USTEC,US500,...` para índices), `--interval`, `--port`.

Pares com o dólar na frente (USDJPY, USDCAD, USDCHF) cotam em outra moeda; o painel converte lucro
e valor do pip para US$ com o preço atual. Assume conta em USD.

### O que a tela mostra

| Bloco | O que mostra | De onde vem |
|---|---|---|
| Relógios e sessões | Local, UTC, Xangai, Tóquio, Londres, NY; sessões Forex (24 h, domingo 17h a sexta 17h de NY), China (Xangai/Hong Kong), Tóquio, Londres e NY; pausa diária da CME e rollover FX (17h NY). Em cada sessão, a **faixa de maior volatilidade** (amarela na linha do tempo): as horas em que os ativos daquele mercado mais se movem, medidas no "movimento típico por hora" (~30 dias de M5), com quantas vezes o normal | `src/live_clock.py`, horário de verão de EUA e Reino Unido |
| Próximos eventos | Tóquio e fix de Tóquio, Frankfurt, Londres, dados EUA/Canadá 08:30 e 10:00, vencimento de opções FX (NY cut), fix WM 16h Londres, COMEX, fixings LBMA de ouro e prata, EIA/API, FOMC, settlement do Brent, funding cripto; filtrados pelos ativos da lista | `src/live_clock.py` |
| Δ dia / Δ 24h | variação desde a abertura do dia do próprio ativo (18h NY para metais e petróleo, 17h NY para moedas, 00h UTC para cripto) e nas últimas 24h | M1 |
| Exaustão | percentil do \|Δ24h\| no histórico do ativo e z-score | H1 |
| Polaridade VWAP | lado do preço frente ao VWAP do dia e há quanto tempo | M1 |
| Níveis próximos | PDH/PDL/PDC, abertura, ONH/ONL (nas moedas europeias = faixa da Ásia), faixa de abertura da sessão principal (ORH/ORL), VWAP; distância em ATR | M5 |
| Vol. relativo | volume dos últimos 15 min ÷ mediana do mesmo horário em 20 dias; `$` quando é volume financeiro real (BTC/ETH) | M5 / OKX |
| Fluxo 5 min | **REAL** em BTC, ETH, ouro, prata e WTI (negócios dos perpétuos da OKX); **PROXY** nos CFDs da Exness/MT5 (ticks de cotação subindo vs caindo); vazio nas moedas da fonte pública | ticks |
| ATR M5 · spread | ATR do M5 (stop/alvo padrão) e o spread em pips ou pontos e em % do ATR (`≈` = estimado) | tick + M5 |
| Seletor de stop (1×, 2×, 3× ATR) | no topo da tabela. Muda o tamanho do stop (= alvo) do trade 1:1 em todo o painel: coluna de stop e peso do spread, acerto histórico, acerto mínimo, alertas de custo e o stop padrão da calculadora. Prazo do trade: 1 h, 3 h e 6 h. A escolha fica salva | `src/live_study.py` |
| Acerto hist. 1:1 | quantas vezes um trade 1:1 (alvo = stop = 1, 2 ou 3 ATR M5, conforme o seletor) deu certo quando o ativo esteve na mesma situação de agora: lado do VWAP, sentido dos últimos 15 min e período do dia, nos últimos ~30 dias. O número é a taxa **ajustada pelo tamanho da amostra** (puxada para a média quando há poucos casos: 3 em 4 não é 75%); embaixo, o acerto necessário para pagar o spread. Verde = acima do necessário com folga estatística (intervalo de 95% inteiro acima); amarelo `±X` = pode ser acaso; cinza = menos de 40 casos independentes; vermelho **✕ evitar** = nem o melhor lado paga o custo. Número e cor nunca se contradizem (teste automático) | M5, `src/live_study.py` |
| Estudos | força do dia (movimento desde a abertura ÷ amplitude típica de 20 dias, e quanto da amplitude já foi usada); mapa de correlação de retornos de 15 min em 10 dias; pares correlacionados; leitura resumida | M5 / H1 |
| Minha conta hoje | resultado fechado e flutuante, acerto, payoff, sequência de perdas, drawdown, uso do limite diário | MT5 ou Exness |
| Agenda econômica | notícias de alto e médio impacto da semana (ForexFactory) e reuniões do FOMC (site do Fed), em português, com projeção e valor anterior, os ativos afetados e a reação típica medida; na tabela, o ativo mostra "▲ CPI em 12 min" e a coluna de acerto vira "notícia" de 30 min antes até 15 min depois | `src/econ_calendar.py` |
| Reação típica a notícias | para cada tipo de notícia × ativo: quantas vezes a hora seguinte mexe em relação ao normal do horário, quanto anda em 15 min (ATR), se o 1º candle de 5 min continua ou devolve, e o **stop que aguenta a reação** (quanto o preço anda contra quem entrou nos 15 min, mediana, e em quantos % das vezes um stop de 1, 2 ou 3 ATR é tocado). Notícias antigas ganham essa medida baixando só o M5 da hora de cada uma (OKX: ouro, BTC, ETH) | `src/news_study.py` |
| Valor divulgado e direção | a agenda pública não traz o valor que saiu: você digita em "Valores divulgados" (ex. 0.4%, 180K). O painel compara com a projeção (acima / em linha / abaixo) e estuda o que cada ativo fez nos 15 min seguintes: "CPI acima da projeção → XAUUSD caiu 4 de 5". Aparece na agenda antes da próxima notícia igual e nos alertas logo depois que você lança | `src/surprise_study.py` |
| Validação ao vivo | a cada candle de 5 min anota o veredito da coluna de acerto (para os três tamanhos de stop) e confere depois do prazo se o trade 1:1 deu certo: mostra o acerto real de "favorável", "inconclusivo" e "desfavorável" | `src/forward_check.py` |
| Viés (por célula e resumo) | cada célula da tabela ganha uma marca: azul = ajuda a compra, vermelho = ajuda a venda, âmbar = cuidado (nível no caminho do alvo, esticado, custo), vermelho forte = não operar, sem marca = não ajuda agora. O sentido e o peso vêm do histórico: para cada ativo e tamanho de stop, o painel mede nos ~30 dias de M5 quantas vezes seguir aquele sinal deu certo num trade 1:1 (recalcula a cada 15 min). Seguir acertou mais de 50%: a cor segue o sinal; menos (o preço costuma voltar): a cor vai contra; perto de 50%: sem cor. A coluna "Viés" soma os votos, mais o empurrão do DXY: COMPRA/VENDA cheio, leve, neutro, ou apagado com o motivo de não operar (notícia, custo, nenhum lado paga o spread). A tabela "Quanto seguir cada sinal das colunas acertou" nos Estudos mostra os números | `src/column_bias.py` |
| Dólar (DXY) | o DXY é calculado em tempo real pela fórmula da ICE com os 6 pares à vista (o da Yahoo chega com ~10 min de atraso; conferido: ~2 bps do oficial). O quadro diz se o dólar está FORTE, FRACO ou NEUTRO hoje (quanto andou ÷ dia típico, confirmação pelo VWAP e pelos 15 min) e, para cada ativo: a ligação medida (correlação e beta dos retornos de 15 min em 10 dias), o efeito esperado hoje contra o que ele fez (segue / contra = força própria / descolado) e por que costuma reagir | `src/dxy_study.py` |
| Alertas | faixa horizontal abaixo da tabela. Cor pelo sentido: verde = alta ou a favor, vermelho = baixa ou risco, amarelo = atenção. Viés forte de um ativo (com as colunas que sustentam), **viés que virou** (aviso para proteger ou sair, por 10 min), dólar forte/fraco e quem ele pressiona, início da faixa mais volátil de cada mercado, limite diário, HMR (Exness), janelas de notícia, custo, lotes grandes, derivativos cripto. Volume, exaustão, VWAP e nível próximo não geram alerta sozinhos: aparecem com cor na tabela e entram no viés | `src/live_metrics.py` |
| Detalhe do ativo | sparkline com níveis, CVD de BTC/ETH, perfil horário, derivativos, calculadora de lote em pontos, diário | — |

**Alertas.** São refeitos a cada atualização: só aparece o que vale agora. Cada um mostra desde
quando vale ("novo" nos 2 primeiros minutos). Se o painel parar de atualizar por mais de 15 s, os
alertas ficam apagados com o aviso "podem não valer mais".

**Estudos que acumulam.** Tudo fica no banco local (`data/currency_strength.db`, fora do git e
preservado pelo `mac/atualizar.sh`): cada semana de agenda lida, cada notícia medida (uma vez só) e
cada veredito conferido. Na primeira execução o painel também baixa ~2 anos de H1 em segundo plano
(uns 5 minutos) e mede as reuniões do FOMC desse período e os dias de dado forte dos EUA às 08:30 e
10:00 de NY, detectados pelo pico simultâneo nos pares de dólar e no ouro (rótulo "detectado"; sexta
entre os dias 1 e 7 vira "provável payroll"). A partir daí, cada CPI, payroll, PPI, FOMC etc. com o
painel aberto entra com a agenda oficial e medição em M5. O ForexFactory não informa o valor
divulgado, então o estudo mede o tamanho e o comportamento da reação, não a direção pela surpresa.
`--no-calendar` desliga tudo isso.

**Modo foco (padrão).** O botão "Modo foco" ao lado do seletor de stop deixa só Ativo, Viés, Preço,
Δ dia, **Por quê** e Stop · spread. "Por quê" mostra as colunas que mais pesam no viés como etiquetas
(azul = a favor da compra, vermelho = a favor da venda, amarelo = cuidado, roxo = não operar; passe o
mouse para o detalhe) e, embaixo, o motivo principal em uma linha. Sem ordem escolhida, quem dá para
operar e tem o viés mais forte sobe para o topo; "não operar" desce. "Ver tudo" volta às 11 colunas;
a escolha fica guardada no navegador.

**US30, JP225 e HK50 em tempo real (MEXC).** Os três vêm do PREÇO DE ÍNDICE público da MEXC
(média de fontes externas que a corretora usa nos perpétuos, atualizada a cada 1–2 s), com o volume
dos negócios do perpétuo. Conferido em 2 dias de candles de 1 min contra os futuros oficiais (YM, NIY
e Hang Seng): mesmo minuto, sem defasagem, correlação de 0,95 (US30), 0,77 (JP225) e 0,91 (HK50).
O preço negociado dos perpétuos é fino demais no JP225 (spread ~170 pontos), por isso o índice. Limites:
o índice do US30 fica parado entre ~22:00 e ~00:00 UTC (a linha mostra "cotação parada"; o CFD da
Exness volta às 23:00 UTC); o HK50 segue o pregão diurno e o noturno de Hong Kong (09:15–03:00 de
HK), fora disso "fechado · abre em X"; o nível pode diferir algumas dezenas de pontos do CFD (base
entre índice e futuro). O histórico longo (estudo de notícias) segue pela Yahoo: YM, NIY e ^HSI.
CHINA50 continua fora do padrão: a única fonte gratuita é o ETF 2823.HK, com ~15 min de atraso e só
no pregão diurno. Ativo com atraso de 5 min ou mais fica como "não operar" (roxo listrado) e não
dispara alerta de viés nem de virada. O Brent (UKOIL) vem do perpétuo BZ da OKX, em tempo real e com
fluxo de negócios. Os pares de moedas vêm da Yahoo sem atraso, mas a cotação só muda a cada ~30–60 s.
O valor do ponto do JP225 é convertido de iene pelo USDJPY ao vivo e o do HK50 de dólar de HK; os
spreads (2,5, 7 e 6 pontos) são estimativas, corrija com `--spreads`.

**O que o histórico mostrou sobre as colunas** (30 dias, 10 ativos, trade 1:1): nenhuma coluna
sozinha passou de ~2 pontos acima de 50%. Os efeitos mais estáveis: cruzamento recente do VWAP
costuma falhar (47,6%), seguir um pico de 5 min perde (47%), movimento de 15 min sem volume volta
(47,5%), dia de tendência continua (51%; nos índices com stop 2×, 55–65%) e, nas moedas, seguir a
tendência intradiária perde (47–48%). Por isso o viés é calibrado por ativo e encolhido para 50%
quando a amostra é pequena; espere ver muito "neutro".

**Acerto histórico não é previsão.** Os casos vizinhos se sobrepõem (o estudo conta casos
independentes, não candles), são poucos dias, e o "favorável" muitas vezes só reflete a tendência
do mês. Num estudo de 30 dias com 11 ativos, nenhuma combinação de VWAP × momentum × horário ficou
longe de 50% no agregado; o que mais pesa é o custo: com stop de 1 ATR M5 o spread da conta
Standard exige 52–55% no ouro e no BTC, mas 60–80% nas moedas.

**Limites:** moedas não têm volume centralizado; metais e petróleo da Exness são CFDs. Nos dois
casos a corretora entrega atividade de cotação, e o fluxo vira proxy. O fluxo real dos futuros
(CME/ICE) existe, mas é pago. BTC e ETH são os únicos com fluxo de agressão real (OKX), e mesmo ele é
de uma exchange, não do mercado inteiro.

Arquitetura: `src/live_source.py` (MT5, Exness ou demo; `src/exness_api.py` assina as requisições
com Ed25519 e mantém os WebSockets de ticks e eventos) → `src/live_engine.py` (monta o snapshot;
`src/live_assets.py` define o dia e as sessões de cada ativo; `src/crypto_flow.py` traz a OKX) →
`src/live_metrics.py` (funções puras, testadas) → `scripts/live_dashboard.py` (servidor HTTP da
biblioteca padrão, Server-Sent Events, só em 127.0.0.1) → `dashboard/index.html` (sem dependências
externas).

## Decisões de design tomadas nesta fase

- **Convenção base/quote dos 28 pares**: ordem de precedência de mercado
  `EUR > GBP > AUD > NZD > USD > CAD > CHF > JPY` (`src/pairs.py`). É a convenção padrão com que
  os pares já são cotados/expostos pelos brokers — não é uma escolha arbitrária, e importa para o
  sinal do retorno na decomposição de força (Seção 3.0 do estudo).
- **Janelas de sessão (Tóquio/Londres/NY/overlap) usadas aqui são só para segmentação descritiva
  do relatório de spread da Fase 1** — aproximações padrão de mercado em UTC, sem ajuste de
  horário de verão. Isso é diferente e não deve ser confundido com a definição final da "janela
  de sessão" do índice de força, que é decidida empiricamente no backtest (Fase 4).
- **Histórico de candles vem da Dukascopy, spread real vem só do MT5/Exness ao vivo** — nunca o
  contrário. O campo `spread` que o MT5 retorna em candles históricos, e o `broker_spread`
  calculado a partir dos ticks da Dukascopy, são guardados só como referência secundária —
  nenhum dos dois é a fonte do levantamento de spread da Fase 1 (Seção 6 do estudo), que exige
  amostragem ao vivo da corretora real.
- **Preço usado nos candles reconstruídos da Dukascopy é o mid ((ask+bid)/2), não o bid.** Evita
  embutir metade do spread na série de retorno usada para decompor a força (Seção 3.0) — o custo
  de spread é tratado à parte e uma única vez, no filtro de pares operáveis da Fase 3.
- **Detecção de gaps** (`src/gaps.py`, compartilhada pelos dois downloaders): registra em
  `data_gaps` qualquer intervalo entre candles consecutivos maior que ~3 dias (tolerando o gap
  normal de fim de semana). Recalculada sobre o histórico completo do par a cada execução, para
  não perder gaps de execuções anteriores nem duplicar registros ao retomar.

## O que falta para a Fase 1 estar de fato completa

Ver `reports/fase1_relatorio.md` para o estado atual e os próximos passos concretos.
