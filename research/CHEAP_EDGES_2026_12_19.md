# Cheap edges: is there a class of near-zero-cost ideas worth mining? (2026-12-19)

**Short answer: no class you can mine hard. There is one narrow trade that pays for real (hedged crypto
cash-and-carry), it replicated on venues and dates it had never seen, and it is worth far less than its Sharpe
suggests.** Everything else either costs too much, is just market exposure, or can't be told apart from luck.

Code: [`cheap_edges_2026_12_19.py`](cheap_edges_2026_12_19.py). Raw results: [`cheap_edges_2026_12_19.json`](cheap_edges_2026_12_19.json),
per-experiment overlay results in `cheap_edges_2026_12_19_overlay.csv`. Every judged run went into a **copy** of the
experiments database: the live ledger, and the bar later ideas have to clear, are unchanged.

## 1. Trade less (no-trade band), re-run on every built-in experiment

New engine option: `band` (`vector.run_weights`, `Lab.backtest(..., band=)`, `BacktestInputs.run(..., band=)`). A
position already held on the same side is resized only when it is off target by at least `band` of equity. Opening,
closing and reversing a position always trade. `band=0` (the default) leaves every earlier result unchanged.

| | experiments |
|---|---|
| re-run (built-in strategies; model-written code needs Docker, which was off) | 1,064 |
| could not re-run (Binance.US books too thin to price orders at the configured account size) | 223 |
| profitable before costs | 725 |
| profitable after costs | 507 |
| **killed by costs** (Sharpe > 0 before costs, ≤ 0 after) | **218** |
| of those, positive with a 2 % / 5 % / 10 % band | 28 / 44 / 48 |
| … and also positive over the last 30 % of the sample | 10 / 16 / 20 |

- A band is a free, small improvement: median Sharpe **+0.03** at 5 %, median turnover cut 16 %. It cuts little
  turnover because most of these rules' trading comes from their signal flipping, not from small resizes.
- The rescues are weak: their Sharpes are 0.1–0.4, and only about a third stay positive in the most recent stretch.
  Some rescued Sharpes come out *above* the before-cost Sharpe, because holding drifted weights is a slightly different
  strategy, not just a cheaper one. Treat any rescue as a new idea that still has to pass the luck test.
- So costs are not what kills most ideas. Out of 1,064 experiments, 339 lost money even before costs, and only 218 were
  lost to costs.

## 2. Slow risk premia: `risk_premia_blend` (new strategy)

Twelve-month trend, 12-1 month momentum and a 5-year reversal standing in for value, averaged together, sized by
inverse volatility, rebalanced monthly with a 2 % band. The settings come from published research, so nothing was
tuned. There are two versions: long-short, and a long-only book tilted toward the signals.

| universe | verdict | out-of-sample Sharpe (best / long-short) | buy & hold | cost / year | after removing exposure |
|---|---|---|---|---|---|
| yahoo/multi_asset_etfs | inconclusive | 0.65 / 0.22 | 0.70 | 0.2 % | −0.17 |
| yahoo/futures_majors | inconclusive | 0.54 / 0.28 | 0.34 | 0.1 % | −0.10 |

Costs really are near zero, and the long-short premia are positive but small (Sharpe 0.22 and 0.28). That version is not
market-neutral: trend and inverse-volatility sizing leave it 26–43 % net long on average. On futures the long-only version had about half buy-and-hold's worst drop (−23 % against −53 %). But its
return is explained by holding the assets themselves, and a Sharpe below 0.3 over these sample lengths can't clear
the luck test. These are returns you are paid for holding the assets, not skill. They are worth holding as a cheap, diversified
core, not mining.

*Corrected 2026-12-26: the first version ranked instruments on a scale that averaged above zero, which gave the long-short
book an extra long tilt (its Sharpes read 0.31 and 0.36). The rankings now average zero and this section was re-run. The
verdicts did not change.*

## 3. Getting paid: crypto cash-and-carry replicated; VIX roll yield tested

**Cash-and-carry (hold spot, short the perpetual when its funding is rich).** The lab's three promising ideas were all
this trade, judged on Binance spot against the Hyperliquid perpetual from 2023-07 to 2026-11. `mqlab replicate` ran
each once with its frozen settings on **Binance spot against the Binance USD-M perpetual, 2020-01 to 2023-06**: other
venues, dates that don't overlap the original.

| | Sharpe | t-stat | needed | return over 3.5 years | worst drop | result |
|---|---|---|---|---|---|---|
| BTC (id 51) | 5.56 | 10.4 | 2.13 | +19.1 % | −1.5 % | replicated, stays promising |
| ETH (id 52) | 7.35 | 13.7 | 2.24 | +33.3 % | −1.0 % | replicated, stays promising |

Read the Sharpe carefully. Return per year, same Binance pair:

| | 2020–23 | 2023–26 |
|---|---|---|
| BTC, funding earned / costs / net return | 7.3 % / 1.8 % / **5.1 %** | 2.3 % / 1.0 % / **1.3 %** |
| ETH, funding earned / costs / net return | 11.3 % / 1.6 % / **8.6 %** | 3.4 % / 1.4 % / **1.9 %** |

- Funding has fallen by about two thirds since the 2021 bull market. The trade is crowded now.
- The backtest pays nothing on idle cash or margin. In reality those would sit in T-bills or similar, so the real
  edge from 2023–26 is roughly **T-bill yield + 1.5–2 % a year**. The price of that extra is exchange and custody risk
  (FTX), stablecoin risk, and moving collateral between venues. The engine assumes both legs are rebalanced free and
  instantly every day, and models no liquidation.
- A 5 % band cuts its trades by 85–90 % (BTC 2023–26: 832 → 66) and raises its Sharpe by 0.2–0.5. Rebalancing weekly
  or with a band is the realistic way to run it.

**VIX futures roll yield (short the front VX contract while it trades above spot VIX).** Run on individual Cboe
contracts from 2013 to 2026, rolled 5 days before expiry, every roll charged, a quarter of the account short.
Verdict: **inconclusive**. Out-of-sample Sharpe 0.39 (holding it long instead: −0.51). Costs 2.8–3.1 % a year. Always
short: −28 % in one day on 2018-02-05 and a −49 % worst drop. A contango filter of 5 % shrinks the worst drop to −24 %.
This is paid insurance-selling with crash risk, not a cheap edge.

## 4. Size as an advantage (small markets)

Not implementable with this lab's data, and the data argues against it. Below is one round trip's cost as a share of
a typical one-bar move (`data/testable_universes.json`):

| market | cost / move |
|---|---|
| futures majors, multi-asset ETFs, sector ETFs | 0.04–0.06 |
| large US stocks | 0.08–0.16 |
| DeFi pools (geckoterminal) | 0.43–0.64 |
| OSRS high-value items | 2.7 |
| Argentine peso parallel market | 10.3 |
| EVE Online | 18–34 |

The small markets big funds ignore are exactly the ones where costs eat every move. A real capacity edge would need
small- and micro-cap stocks with dated spreads, or venues where you earn the spread (as a market maker) instead of
paying it. The lab has neither.

## What to do with this

1. Treat cash-and-carry as the lab's only real finding. If it is ever run, measure it against T-bills, not zero.
   Rebalance with a band, and size it for venue risk. The two US-venue universes start passing data in
   about 2027-04, once 120 days of Coinbase funding have been recorded.
2. Use `band=0.05` for any slow strategy. It's a free, small improvement, not an edge.
3. Hold slow premia as a diversified core if wanted. Don't expect the judge to call them edges: by design, the judge
   doesn't count exposure as an edge.
4. Raise the evidence bar, not the search rate. Every idea judged makes the next one harder to pass.
