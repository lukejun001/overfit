# Guide

How to install the lab, what each command does, how ideas are judged and how to change the settings. The
[README](../README.md) is the short version. For data sources and keys see [DATA.md](DATA.md).

Nothing here places a real order. The lab backtests and runs simulated ("paper") accounts only.

## Install

For the guided installer and an existing paper portfolio see [Move to a new computer](TRANSFER.md). The manual installation follows.

You need Python 3.11 or newer and git. Check the version first: `python --version` (`python3 --version` on
macOS and Linux). It was tested by hand on Windows and Linux, with Python 3.11 to 3.14. macOS was not tested by
hand; the CI workflow runs the offline tests there.

Install from a clone, with `-e`. A plain `pip install .` is not supported: the lab finds `lab.toml`, `data/` and the
ledger next to the source tree.

**Windows (PowerShell).** Clone to a short path.

```powershell
git clone https://github.com/lukejun001/overfit C:\src\overfit
cd C:\src\overfit
python -m venv .venv
.venv\Scripts\Activate.ps1          # refused? run: Set-ExecutionPolicy -Scope Process RemoteSigned
python -m pip install -e ".[dev]"
```

**macOS and Linux.**

```bash
git clone https://github.com/lukejun001/overfit
cd overfit
python3 -m venv .venv               # Ubuntu: sudo apt install python3-venv  first
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

The install takes about a minute and about 240 to 360 MB. After it, `mqlab <command>` works as well as
`python -m mqlab <command>`. This guide uses the second form.

Three traps:
- **Python too old.** On Python 3.10 an old pip can spend minutes backtracking instead of saying the Python is too old.
- **Long Windows paths.** A path over 260 characters breaks `pip install`, unless Windows long paths are enabled.
- **Ubuntu.** `python3 -m venv` fails until `python3-venv` is installed.

### First three commands

```bash
python -m mqlab doctor        # is this machine ready, and what is unlocked
python -m mqlab quickstart    # one published result, reproduced on your machine
python -m mqlab app           # browse every idea in your browser
```

`doctor` checks Python, packages, network, Docker, model, which keys are set (names only, never values) and which
research universes are unlocked, then prints the one most useful next step. It exits with 0 when the keyless path
works. `doctor --offline` skips the network check and `doctor --json` prints JSON.

`quickstart` needs no key, no model and no Docker. It downloads a few megabytes of public daily prices from Yahoo and takes
about ten seconds. On a fresh clone it first loads the published ledger (`experiments/ledger.jsonl`) into your local
ledger (`data/experiments.sqlite`), so the luck test counts every idea already tried. It then re-judges one published
idea with today's rules and prints the published verdict next to yours. The re-run happens on a throwaway copy:
nothing is added to your ledger, so you can repeat it.

`quickstart --empty` starts from an empty ledger instead: it judges one built-in idea and records it. With nothing
else in the ledger the luck bar is as low as it gets, so that idea can come out `promising`; the output says so.

Ideas loaded from the published ledger can be browsed, counted and re-tested (`test ID --retest`). They cannot be
promoted until they are re-judged on your machine, because the published file does not carry their holdout record.

## On-demand research

Run from an editable checkout with the virtual environment activated. Use `mqlab doctor` to check
Docker and the ledger. On a fresh installation run `mqlab quickstart` once to load the published
trials so that repeated tests count against new ideas. Keep your computer awake for the run.

**From the current Codex or Claude Code chat**, open the repository and ask for a timed research
session. AGENTS.md and CLAUDE.md describe the workflow. Chat mode opens a time and trial budget.
The agent or user submits each file. A chat session uses the current conversation for design and
conceptual novelty review. Overfit checks wording against the ledger and evaluates code in Docker.

```bash
mqlab session start --agent chat --hours 4 --max-ideas 12 --dashboard
mqlab brief
mqlab session submit examples/my_first_idea.py
mqlab session note "Compare the result with market exposure before trying another mechanism."
mqlab research-report
mqlab session stop
```

**For an autonomous run**, choose one of the following commands. Each command keeps the terminal
busy while the selected CLI proposes, writes, reviews and revises signals. It uses that CLI's login
and allowance. A round can require multiple calls. To test a login, run `mqlab llm codex` or
`mqlab llm claude`. Each sends a small test prompt. Use `--model` to select a specific CLI model.

```bash
mqlab session start --agent codex --hours 4 --max-ideas 12 --dashboard
mqlab session start --agent claude --hours 8 --max-ideas 20 --universe yahoo/etfs_1h --objective "Study intraday ETF reversals"
```

The default scope includes Yahoo equity and ETF groups. Repeat `--universe` to restrict it. Each round
rotates the first group and checks access, cost and data availability. Use `mqlab brief` to inspect
the candidates, rules, known results and untried published effects. A prompt includes the objective,
recent journal entries and prior research summaries. Only include information you want the selected
provider to receive. The lab keeps the locked holdout out of its prompts.

| Command in another terminal | Effect |
| --- | --- |
| `mqlab research-status` | Show activity, limits, verdict counts and the dashboard path. |
| `mqlab session dashboard` | Open the local HTML progress page. |
| `mqlab session note "…"` | Store an observation or direction for upcoming rounds. |
| `mqlab session pause` | Finish the current round and pause. The wall clock continues. |
| `mqlab session resume` | Continue a paused or interrupted session within its original budget. CLI mode runs in the foreground again. |
| `mqlab session stop` | End the session and interrupt any active worker. |
| `mqlab session history` | List session IDs. |
| `mqlab research-report --id ID` | Show all round outcomes, notes and replication candidates. Omitting the ID selects the latest run. |

Defaults are four wall-clock hours, 12 attempts including failures and 900 seconds per round
(`--timeout`). The first limit reached wins. Set up to 24 hours per session. One low-priority worker
runs at a time with single-thread numerical libraries. Before each round the driver waits for system
CPU use below the `--max-cpu` threshold (80 percent), `--min-free-gb` of available RAM (2 GiB) and
2 GiB of available disk. These are start conditions. Docker enforces its own one-CPU limit on each
signal. On macOS the worker uses a shared temporary directory and can restart an existing default
Colima context. Other Docker installations should be running before you start.

The driver bounds slow network and model calls, moves to another eligible group after failed probes,
and backs off after unsuccessful rounds. Three consecutive errors or skipped rounds pause an automatic
run. Review the last message before resuming. Interrupted ideas with a ledger entry are reconciled on
the next status check or resume. Partial trials are recorded as errors. Session limits operate
independently of the scheduled research budget.

Session state and reports live in `data/sessions/`. Judged ideas use the shared SQLite ledger and
archived signal files. Run `mqlab app` to refresh the full experiment browser. Session runs stop at
the research verdict. A promising result still needs independent replication. Publishing, scheduling
and paper deployment are separate operations.

## Intraday stock replay

### Queue research from Codex or Claude

In a chat session, have the reasoning model write a JSON array of independent rules into
`data/sessions/ideas/batch.json`. Use one entry per hypothesis. The supervisor validates the
whole array, stores it in the journal and processes a single job at a time.

```bash
mqlab session start --agent chat --universe alpaca/sp500_2015 --universe yahoo/country_etfs --hours 4 --max-ideas 30 --weekly-limit 50 --coder codex:gpt-5.6-luna
mqlab session enqueue data/sessions/ideas/batch.json
mqlab session drain --limit 1
mqlab session queue
mqlab session drain
mqlab research-report
```

Use a coder available to the signed-in account. A proposal has `engine` set to `proposal`, a title,
reason, universe and instruments (a list or `"all"`). The coder compares it to previous mechanisms,
writes the signal and reviews or repairs it inside the usual validation loop. An intraday object uses
the schema in `examples/opening_range.json` and runs without a language model. A Python submission
continues to run inside Docker. With `--agent codex` or `--agent claude`, `--model` controls the
researcher and `--coder` can select a separate provider and model for implementation and review.

The optional Codex weekly ceiling checks the signed-in CLI account before each round, at model calls,
and periodically during a run. These are sampled readings of shared usage. An unavailable meter or
reached threshold pauses the session. After a pause use `session resume`, then `session drain` for
a chat queue. A drain shares temporary intraday history across its rounds. Each round starts a fresh
portfolio. Entries rejected for errors stay visible in the journal.

### Building a native rule

Start from the example. Each of the following fields takes a single value. Python assembles the chosen
components and charges every tested rule as another trial on overlapping instruments.

| Field | Values |
| --- | --- |
| `setup` | `opening_range_breakout`, `failed_breakout`, `vwap_reclaim`, `pullback`, `gap_fade`, `gap_recovery`, `gap_extension`, `gap_fill_rejection`, `liquidity_sweep`, `volume_impulse`, `exhaustion`, `vwap_stretch`, `opening_reversal`, `late_momentum`, `range_reversion`, `momentum` |
| `condition` | `all`, `premarket`, `quiet_pre`, `gap`, `aligned_gap`, `opposed_gap`, `extreme_volume`, `compressed`, `expanded`, `liquid`, `small_gap` |
| `regime` | `all`, `uptrend`, `downtrend`, `volatile`, `quiet`. Prior SPY close vs 20-session mean or 20-session annualized volatility vs 20%. |
| `start_entry`, `last_entry` | New York clock times, inclusive start and exclusive end |
| `exit_mode` | `bracket`, `time` (uses `hold_minutes`), `trailing` (ratchet on completed minute closes), `vwap` (next open after adverse cross). All keep a protective stop and mandatory close. |
| `sizing` | `atr` (risk from current daily capital), `fixed_risk` (risk from initial capital), `equal` (equal allocation across slots). All retain the position cap. |

VWAP accumulates the opening bar and subsequently completed minutes, using each bar's volume-weighted
price when present. The stock condition applies to the morning shortlist. A regime filter can leave the
portfolio in cash. The original breakout alone supports stop or limit entries. Other signals enter at
the next minute open after a completed five-minute decision window.

### Running a replay

Run `mqlab intraday examples/opening_range.json` with historical Alpaca data access. A chat session
scoped to `alpaca/sp500_2015` can use `mqlab session submit examples/opening_range.json`. The JSON
selects native order logic and cannot execute user code. For another experiment, copy the JSON and
change the hypothesis and rules. Identical settings and dates count once. The ledger and
`data/intraday/<id>/report.html` contain the result. The companion CSVs cover the walk-forward period.

- The fixed end-2015 list includes the 492 instruments with a shared Alpaca ticker date. Ten need a
  different mapping. Each scan uses available listings, honors known ticker cutoffs and requires a
  full prior history. It ranks by first-five-minute volume relative to the previous 20 opening
  ranges, separately from the trailing mean of daily volume. It records 09:00–09:30 Eastern volume
  and the opening gap. Raw prices keep the $5 filter historical. The scanner excludes extreme gaps
  and resets rolling estimates after a possible split. This heuristic can also exclude genuine moves.
- A green opening candle permits a long and a red candle permits a short. Flat candles drop out.
  The default waits for a complete five-minute close beyond the range, then enters at the next
  minute open. Set `entry` to `stop` to trigger one cent beyond the opening range, or `limit` for
  a pullback to the boundary after confirmation. Limit fills require a trade through the level.
  Each stock gets one attempt per day. The first experiment ends entries before 11:30 Eastern.
- Sizing uses the preceding 14 daily true ranges, a stop distance rounded up to cents, whole shares,
  0.1% planned risk, 10% maximum entry weight and a cap based on recent completed volume. Gross
  entry notional is limited to the account. The target is twice the stop distance. The book marks
  risk each minute and liquidates at the next available open after a 1% loss trigger. Gaps can exceed it.
  Stops take priority when both exits are possible and the open cannot resolve the order. Regular
  liquidation starts five minutes before the exchange close, including short days. A missing final exit
  invalidates the run. Short locates and queue positions are unobserved.
- The model doubles spread and slippage in the first half hour and applies 1.5 times in the last
  half hour. These multipliers are assumptions. It charges fees, size-dependent impact and one day
  of modeled short borrow. The benchmark is adjusted SPY. The judge receives daily portfolio returns,
  including days in cash, with a separate starting balance for the walk-forward period. The final
  holdout stays sealed. The weight-based paper trader cannot replay intraday brackets.

## Verification and paper observation

Declare `decisions_per_year` before testing. Count distinct trading dates with an expected
position change (1–252, default 126). New trials reserve about 15% to 40% of dates, keeping
whole sessions together. Histories under a year retain the exploratory split. The saved
`power_plan` reports the first reserved date, the evidence shortfall and the suggested history
length. A retest preserves the prior split. Avoid changing dates to reclassify seen returns.

```bash
mqlab verification power --days 504 --decisions-per-year 12 --effect 1 --trials 39
mqlab verification calibrate --simulations 5000 --seed 1731
```

The power estimate assumes independent Gaussian daily returns and targets 80% power for the
specified annual residual Sharpe. It is a planning approximation for one statistical test.
The standalone command uses a one-sided 2.5% level divided by the trial count. The observer
uses the stricter calibrated cutoff. Check `forward.power.target_within_schedule` for whether
the last planned checkpoint could reach that target. A weak signal can remain unresolved.

Use `mqlab verification audit --session ID` after research. It combines local trial metadata with a
read-only Turso snapshot when configured. The index hashes the assets, rule, parameters and windows
to reconcile trials even when the numeric IDs collide. It keeps variants and rejected attempts.
Only evaluated variants enter the trial correction. The fingerprint is a proxy for economic identity.
Run `mqlab verification review --session ID` to recompute the scores and selection diagnostics from
the saved audits. `--refresh` on an audit reruns the execution checks. Audit output lives under
`data/verification/`. Quote samples require Alpaca historical data. Generated signals need Docker
and an intact archived implementation. The independent daily replay also needs NautilusTrader.

New automatic promotions require a current adjusted score of at least 0.95, a successful
nonoverlapping replication of the selected experiment, positive stress results, a reproduced baseline,
execution confirmation, sufficient historical quotes and positive block-bootstrap lower bounds.
The selection check uses eight contiguous blocks and all 70 symmetric train/test splits on shared
walk-forward dates. It requires at least four comparable rules, 160 common dates and fewer than half
the training winners falling to or below the median out of sample. Scope and composition of the
comparison group matter. These cutoffs are research settings. Qualification expires when the trial
inventory changes, and a configured remote inventory must be refreshed within 24 hours.

The final sealed check requires at least 252 trading dates and 20 distinct trading decision dates,
positive net performance and positive lower bounds after benchmark exposure. Recover missing
evidence with `mqlab verification migrate --session ID`. It compares the original length,
return, volatility and drawdown before writing any recovered results. A structurally short
window requires a separate future validation period. Those dates cannot also count toward
confirmation. A sufficiently sampled failure remains a failure. Original verdicts are preserved.

The observer records SPY and SHY as market and short Treasury proxies. Only complete,
consecutive-session returns with same-day closing marks captured 16 minutes to six hours
after close can count. Recovered history after downtime stays in account records. Use
`mqlab verification review --session ID --refresh` to refresh the trial index and inspect
`forward`, the number of eligible days and the next checkpoint.

A paper-eligible rule can become `confirmed` at one, two or four times the minimum window
(typically 252, 504 and 1,008 sessions). Both net and beta-adjusted returns must pass
block bootstrap checks and the Newey-West t threshold. A subsequent checkpoint failure
changes the state to `degraded`. There are no further automatic looks after the last one.
The cutoff of 4.52 covers up to 39 accounts under the simulated settings, with an analytic
adjustment for larger groups. Calibration simulates the necessary t screen under three
Gaussian dependence settings. Its rates describe that screen alone. With the dev and
NautilusTrader extras installed, run `python -m pytest -qs tests/test_confirmation.py`
for the full planted trend and noise controls. Paper confirmation cannot guarantee live returns.

For local observation of a completed cohort including failed ideas use these commands.

```bash
mqlab verification enroll --session ID
mqlab verification step --watch 300
mqlab verification status
mqlab verification stop --session ID
```

The observer tracks separate simulated accounts from the next full US session. Daily rules decide on
prior closes and fill at a modeled close. Intraday rules process the completed SIP tape with a 16-minute
delay, replaying stops, targets and risk limits. After downtime it can process eligible completed bars
from the enrollment date. The capture timestamp is recorded alongside the simulated date. It refuses
to revise recorded fills. It does not establish actual queue position, short locates or brokerage fills.
Use Control-C to halt polling and keep the enrollment. A stopped account can be re-enabled by enrolling
it again. Credentials, research history and downloaded data remain local to the application or its providers.

## The pipeline

```text
ideate  ->  test  ->  promote  ->  paper  ->  status          python -m mqlab run   does all five, once
```

| Stage | What it does |
| --- | --- |
| `ideate` | Proposes ideas. `--proposer template`: every built-in strategy on every universe, no model. `spec`: a model picks a built-in strategy and its parameters. `code`: a model writes new signal code. `rdagent`: Microsoft RD-Agent drives the code-writing loop. `claude`: `spec` with `--llm claude`. |
| `test` | Backtests and judges every untested idea (rules below). |
| `promote` | Freezes a tested rule for a forward test. Automatic only for `promising` ideas that also make money on the locked holdout and, for built-in strategies, in a replay through the NautilusTrader event engine. |
| `paper` | One forward step per completed bar, on live public quotes, in a simulated account. Sized as one book (risk parity across correlated groups, volatility target, no leverage) with risk rules. No real order. |
| `status` | The funnel, each forward test against its backtest, and the book as a whole. |
| `app` | Every idea and its result as one web page (`data/app/ideas.html`). |

## Commands

`python -m mqlab --help` lists them all, and `python -m mqlab <command> --help` shows the options of one.

| Group | Command | What it does |
| --- | --- | --- |
| Start here | `doctor` | Check this machine, show what is unlocked, name the next step. |
| | `quickstart` | Load the published ledger and reproduce one of its results. No key, model or Docker. `--empty` starts from nothing. |
| Pipeline | `run` | `ideate`, `test`, `promote`, `paper` and `status`, once. Takes `--proposer`, `--llm`, `--n`, `--universe`, `--adapters`, `--capital`. |
| | `ideate` | Propose ideas: `--proposer template\|spec\|code\|rdagent\|claude`, `--n`, `--universe`, `--llm`. |
| | `test [ID ...]` | Backtest and judge what is untested, or the given ids. `--retest` judges again. |
| | `replicate ID` | Run an idea's frozen rule once on data it was not developed on: `--start`/`--end`, `--instruments` or `--universe`. |
| | `promote [ID ...]` | Freeze tested ideas for forward testing. No ids: every `promising` one that passes the checks. |
| | `paper [ID ...]` | One forward step per completed bar. `--watch SECONDS` keeps stepping. |
| | `status` | Where every idea stands, and each forward test against its backtest. |
| | `stop DEPLOYMENT_ID` | End a forward test and close its simulated positions. |
| | `allocate` | Size the active forward tests as one book. |
| | `monitor` | Write the forward-test report (`data/monitor/forward_tests.md`) and print its summary. |
| | `record` | Save data that venues keep no history of (Coinbase US perpetual funding). The scheduler runs it. |
| | `app [--no-open] [--out PATH]` | Write the ideas page and open it in the browser. `--out` writes it to PATH instead, unopened. `--published --out PATH` builds it from the published ledger alone, in a throwaway database. |
| | `costs` | What one trade costs on each instrument open for research. Takes several minutes. |
| | `universes [--refresh]` | Which markets new ideas may use under `lab.toml`, and why not the rest. |
| | `submit FILE` | Judge your own idea. Needs Docker. |
| | `daily [--force]` | The scheduled research run. Needs Docker and a model. |
| | `schedule install\|status\|remove` | The recurring jobs. |
| | `llm [SOURCE]` | Show which model is used, and make one real call to prove it answers. |
| | `bench [SOURCE ...]` | Score models on five coding tasks with a known answer. |
| Tools | `adapters` | List data adapters and whether each can run here. A missing key is named. |
| | `backtest STRATEGY ID [ID ...]` | One built-in strategy on given instruments. Records nothing. |
| | `verify [ID ...]`, `coverage`, `report` | Fetch real sample data for adapters and run their examples; rebuild the coverage summary; write `docs/COVERAGE.md`. |
| | `ledger [--force]` | Export the ledger to `experiments/ledger.jsonl`. Refuses to replace it with a ledger that has fewer ideas; `--force` does it anyway (`git checkout experiments/ledger.jsonl` restores the file). |
| | `rdagent setup\|health\|status` | The RD-Agent install behind `--proposer rdagent`. |
| Owner's extras | `sync [--status \| --full]` | Copy the ledger to a hosted mirror. |
| | `wrds login\|check\|status` | Store a WRDS login, list what it can read. |
| | `crsp pull\|build\|status` | The local cache of licensed CRSP data. |

`backtest` strategies: `ts_momentum`, `ma_cross`, `mean_reversion`, `xs_momentum`, `pairs`, `vol_target_trend`,
`funding_carry`, `basis_carry`, `risk_premia_blend`, `buy_and_hold`, `equal_weight_rebalanced`. Instrument ids look like
`yahoo:SPY` or `binance_spot:BTCUSDT`. Example: `python -m mqlab backtest ts_momentum yahoo:SPY --start 2015-01-01`.

The first `universes` run, and the first `run` or `ideate`, probes every market live. On a cold clone that takes
about 10 to 12 minutes and about 125 MB, with one progress line per market. The answer is then remembered for 12 hours.

Running `run`, `test` or `submit` rewrites `experiments/ledger.jsonl` from your local ledger: the published ideas plus
yours if you started from the published ledger, only yours if you started with `--empty`. To get the published file
back, use `git checkout experiments/ledger.jsonl`. Do not commit your own ledger in a pull request.

## Your own idea

```bash
cp examples/my_first_idea.py my_first_idea.py       # Windows: copy examples\my_first_idea.py .
python -m mqlab submit my_first_idea.py
```

Docker must be running. The lab runs all outside code, yours or a model's, only in a container with no network. The
first run builds the sandbox image (`integrations/sandbox/Dockerfile`), which downloads a Python base image once. Without
Docker, `submit` refuses in one line and records nothing. No model is needed. `--no-llm` guarantees that none is called;
otherwise a configured model is used only for an extra novelty check.

The file holds three things. [`examples/my_first_idea.py`](../examples/my_first_idea.py) has the full contract.

- `IDEA`: a plain dict with `title`, `reason`, `universe` (a key from `python -m mqlab universes`) and
  `instruments` (`"all"` or a list). A title can be used once.
- `PARAM_GRID`: parameter names to lists of values, at most 8 combinations. Each combination is a trial, and trials
  raise the bar the idea must clear.
- `signal(prices, volumes, funding, params, features)`: returns target weights per bar, as fractions of equity.

Timing: a weight set on bar `t` may use data up to bar `t` and is traded at the close of bar `t+1`. The lab re-runs the
signal on shortened histories and rejects the idea if any earlier weight changes.

A `.json` file with `title`, `reason`, `universe`, `instruments` and `code` also works. A list of ideas is accepted.

## Models (optional)

A model is needed only for `--proposer spec`, `--proposer code` and `daily`. `code` and `daily` also need Docker.
A missing model or Docker is reported at once in one line. Set the model with `--llm` or `MQLAB_LLM` in `.env`.

| Form | Meaning |
| --- | --- |
| `openrouter:<model>`, `openai:<model>`, `nvidia:<model>`, `aihubmix:<model>` | Hosted models. Each needs its own key (see `.env.example`). |
| `ollama:<model>` | A local model through Ollama. No key. |
| `opencode:<provider>/<model>` | The OpenCode CLI. |
| `claude` or `claude:<model>` | The Claude Code CLI, under its local login. |
| `<name>:<model>` | Any OpenAI-compatible endpoint, once `MQLAB_LLM_<NAME>_BASE_URL` (and, if it needs one, `MQLAB_LLM_<NAME>_API_KEY`) is set. |

With nothing set, the lab uses the OpenCode CLI if installed, else the Claude CLI, else NVIDIA if `NVIDIA_API_KEY`
is set. `python -m mqlab llm` shows the choice and makes one test call.

```bash
python -m mqlab llm
python -m mqlab ideate --proposer spec --n 2 --llm ollama:<model>
python -m mqlab ideate --proposer code --n 2 --llm ollama:<model>      # needs Docker
```

The RD-Agent proposer needs WSL2 or Linux and its own setup (`python -m mqlab rdagent setup`).

## How ideas are judged

Every idea goes through the same steps. The constants below are the ones in the code and `lab.toml` today.

| Safeguard | Rule |
| --- | --- |
| Locked holdout | The final window is excluded from parameter selection, idea generation and the initial verdict. It gates qualification after the preceding checks pass. |
| Walk-forward | 4 folds. Parameters are re-chosen using only earlier data. The first training window is 40% of the development sample, capped at 3 years (1 year for a single parameter set). The verdict comes from the stitched out-of-sample blocks. |
| Luck adjustment | A deflated Sharpe ratio of at least 0.95. It counts every earlier idea on the same asset. A ticker from Yahoo, Alpaca, Tiingo or Massive is one asset. |
| Market exposure | The return left after removing buy-and-hold exposure must be positive. A book of up to 10 instruments is also checked against each instrument's own return. |
| Stability | At least half of the parameter sets tried must make money out of sample. |
| Look-ahead check | The signal is re-run on shortened histories. If an earlier decision changes, the idea is rejected. |
| Behaviour check, before any backtest | Code that trades fewer than 10 times, or would spend more than 25% of the account a year on costs (`max_cost_per_year`), is sent back to its author. |
| Costs | Each venue's published fees plus spreads measured from quotes, at the account size in `[costs]` (50,000 by default). |
| No survivorship in stocks | The 502 stocks are the S&P 500 as it stood at the end of 2015, fixed before the sample starts, later delistings included. |
| Replication | A replication must reach a t-statistic of at least 2.0, corrected for every replication recorded so far. On dates that overlap the original sample it can only support a verdict. |
| Forward test | Called "working" only at 182, 365 and 730 days, and only at about 2.13 standard errors (the 5% level split over three looks). It needs 20 marks (`min_marks`) before it is compared with its backtest. |

Verdicts: `promising` (passed every check), `inconclusive` (made money, but not by enough to rule out luck), `negative`
(lost money out of sample after costs), `error` (the run itself failed). Negative results are kept and shown to later
proposers so they are not repeated.

Backtests fill at one bar's close, one bar after the signal. They do not model queue position, latency, margin calls,
borrow availability or taxes.

## Settings

`lab.toml` holds the settings, with a comment on each. Edit it and run again. It describes one owner: a US resident
with venue access to match, Binance.US fees for crypto spot, a 50,000-dollar account and 3 ideas a day on free models.
A new user should change these first.

| Section | Setting | What it does |
| --- | --- | --- |
| `[access]` | `closed_venues` | Venues you cannot use. No idea is proposed there and none is promoted automatically. Default: Hyperliquid, Binance futures, Deribit, OKX swaps. Empty it if you can trade them. |
| `[costs]` | `account_size` | Account size in dollars. Cost depends on it, so backtests and paper accounts run at this size. |
| `[costs]` | `us_equities`, `crypto_spot` | Whose fee schedule is charged (`alpaca` or `ibkr_fixed`; `binance_us` or `binance`). |
| `[research]` | `horizon` | `intraday`, `daily` or `any`. |
| `[research]` | `testable_only` | Offer only markets where the whole chain works today, checked by a live probe. |
| `[research]` | `max_cost_to_move` | Close a universe when one round trip costs more than this share of a typical bar's move (0.5). 0 switches it off. |
| `[research]` | `max_cost_per_year` | The cost limit in the behaviour check (0.25). |
| `[research]` | `free_models`, `ideas_per_run`, `max_ideas_per_day` | What the scheduled run uses and how much it does. Put only models that cost nothing per call in `free_models`. |
| `[forward]` | `schedule_minutes`, `min_marks` | How often forward tests step (15) and how many marks they need (20). |

## The scheduler

`python -m mqlab schedule install` sets up two recurring jobs. `schedule status` shows them and `schedule remove`
deletes them.

| Job | Runs | What |
| --- | --- | --- |
| `mqlab-paper` | Every 15 minutes (`--every MINUTES` or `[forward] schedule_minutes`) | `paper`, `monitor` and `record`. |
| `mqlab-research` | Every hour | `daily`: a few ideas on the `free_models`, up to `max_ideas_per_day` per UTC day. Needs Docker and a model. |

**Windows.** The jobs are Task Scheduler tasks, run as you, only while you are logged on. They run on battery and are
created with "start when available", so a run missed while the machine slept is made up on wake. Nothing wakes the
machine. A run still going after 12 minutes (paper) or 180 minutes (research) is stopped. Launchers and logs are in
`data/schedule/`. If another copy of the lab on the same machine owns the tasks, `install` and `remove` refuse unless
you pass `--force`.

**macOS and Linux.** `install` installs nothing. It prints two crontab lines for you to add with `crontab -e`. Only the
printed output was tested, on Linux. Cron itself was not exercised and macOS is untested. Cron on macOS cannot read
the Documents, Desktop or iCloud folders without Full Disk Access, so keep the clone elsewhere.

Free hosted models are often overloaded, so unattended research runs sometimes produce nothing. The next hour tries again.

## Optional extras

**Storage controls.** Set `MQLAB_SESSION_CACHE=temporary` in the local `.env` to reuse existing market
history and put newly fetched cache files in a disposable folder per on-demand round. The supervisor
removes it after the worker exits, including during normal cancellation. Later rounds can fetch
the same data again. The SQLite ledger, signal code, journal and reports persist. Set
`MQLAB_TURSO_READ_ONLY=1` to inspect the remote ledger with `mqlab sync --status` and skip all
mirror writes from this checkout, including scheduled sync and full sync. Use this when another
computer has a more complete ledger. Sync otherwise replaces remote rows and can delete them.

**An off-machine copy of the ledger (Turso).** Put a free [Turso](https://turso.tech) database's address and a token
for that one database in `.env` (`TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`). Then `python -m mqlab sync` copies the ledger
there, sending only rows that changed. The scheduled research run does the same when it ends. The local file stays the
original. `sync --status` compares row counts and sends nothing.

**WRDS on demand.** For a daily backtest with a built-in price strategy, use the hosted CRSP
database directly. This command makes a single WRDS connection and may prompt for Duo.

```bash
mqlab backtest ma_cross AAPL MSFT --start 2015-01-01 --end 2025-01-01 --wrds
```

WRDS filters the records on the server. The Mac processes the selected rows in memory, prints aggregate
results and saves no price files. Symbols must be unique and listed on the first trading day of the
window. The query follows the same securities through ticker changes. The end date is exclusive.
The limits are 50 stocks and 250,000 combined calendar days. This is a single backtest. The full
historical S&P 500 research groups still use the local build below.

**WRDS and CRSP (university subscriptions).** CRSP is licensed data. It is written only under `data/`, which is
git-ignored, and it must never be published, uploaded or shared. Nothing scheduled connects to WRDS, because each
connection can ask for a two-factor approval.

```bash
python -m pip install -e ".[wrds]"
python -m mqlab wrds login                  # yourself, in your own terminal; you approve a prompt on your phone
python -m mqlab wrds check                  # what the account can read
python -m mqlab crsp pull --yes-connect     # one connection; downloads the raw files
python -m mqlab crsp build --all            # builds crsp/sp500_1995 and crsp/sp500_pit
```

`crsp/sp500_1995` is the index as it stood on 1995-12-31 (the default snapshot), held fixed. It is for replication
only: `python -m mqlab replicate ID --universe crsp/sp500_1995`. `crsp/sp500_pit` follows the index itself and is open to
research and forward tests. More in [DATA.md](DATA.md#licensed-data).

**NautilusTrader replay.** `python -m pip install -e ".[dev,nautilus]"`. Without it, promotion skips the event-engine
replay and says so.

## Library use

```python
from mqlab import Lab

lab = Lab()
bars = lab.history("yahoo:SPY", start="2015-01-01", end="2025-01-01")
res = lab.backtest("ts_momentum", ["yahoo:SPY"], start="2015-01-01", end="2025-01-01", params={"lookback": 60})
res.metrics, res.costs
```

## Repository layout

| Path | What |
| --- | --- |
| `src/mqlab/api.py`, `cli.py` | `Lab`, the Python entry point, and the `python -m mqlab` commands. |
| `src/mqlab/adapters/` | One module per data source or venue. |
| `src/mqlab/sources/` | Point-in-time data that is not prices: SEC EDGAR, CFTC, FINRA, macro release dates, market context, CRSP cache. |
| `src/mqlab/engines/` | Backtest engines: bar-level, NautilusTrader bridge, event settlement, spreads. |
| `src/mqlab/experiments/` | The ledger, proposers and their prompts, the judge (`workflow.py`), the code sandbox. |
| `src/mqlab/pipeline.py`, `paper.py`, `portfolio.py`, `schedule.py` | The pipeline stages, the simulated broker, sizing and risk rules, the recurring jobs. |
| `lab.toml`, `experiments/ledger.jsonl` | The settings; the published ledger, failures included. |
| `integrations/` | The Docker image for generated code; the RD-Agent bridge. |
| `registry/`, `docs/` | Which markets work, from real requests (`COVERAGE.md`); the dated research log (`REPORT.md`). |
| `tests/`, `examples/`, `research/` | Tests, one example per adapter except `crsp`, notes on data sources. |
| `data/` | Fetched data and your local ledger (`experiments.sqlite`). Git-ignored. |

Offline tests: `MQLAB_OFFLINE=1 python -m pytest -m "not live"`. In PowerShell:
`$env:MQLAB_OFFLINE = "1"; python -m pytest -m "not live"`. See [CONTRIBUTING.md](../CONTRIBUTING.md).

## Troubleshooting

Errors print one line naming the cause and the fix. Set `MQLAB_DEBUG=1` to see the traceback.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `python` not found on macOS or Linux; `python3 -m venv` fails on Ubuntu | The command is `python3`; Ubuntu lacks `python3-venv` | Use `python3`. On Ubuntu, `sudo apt install python3-venv`. |
| PowerShell says running scripts is disabled when you activate `.venv` | The default execution policy blocks the activation script | `Set-ExecutionPolicy -Scope Process RemoteSigned`, then activate again, or use cmd.exe (`.venv\Scripts\activate`). `python -c "import sys; print(sys.prefix)"` should print the `.venv` folder. |
| `pip install` runs for minutes, or fails | Python 3.10 or older | Run `python --version`. Install 3.11 or newer and make a new `.venv`. |
| `pip install` fails on Windows | Clone path over 260 characters | Clone to a short path such as `C:\src\overfit`, or enable Windows long paths. |
| `doctor` says it is not running from a clone | A plain `pip install .` was used | Clone the repository and run `python -m pip install -e ".[dev]"` in it. |
| `doctor` or `quickstart` cannot reach the network | No connection, proxy or firewall; or `MQLAB_OFFLINE=1` is set | Check the connection, `HTTPS_PROXY` and any firewall. Unset `MQLAB_OFFLINE`. `doctor --offline` skips the check. |
| A source reports `blocked` and names a variable | Its key is not set | Copy `.env.example` to `.env` and fill in that variable. See [DATA.md](DATA.md#what-needs-a-key). |
| `submit` or `ideate --proposer code` refuses in one line | Docker is not installed or not running | Start Docker Desktop (or the Docker service). Nothing is recorded. |
| `ideate --proposer spec` or `daily` says no model | No model is configured | Set `MQLAB_LLM` and, if needed, its key. Test with `python -m mqlab llm`. |
| `universes`, `run` or `ideate` is slow the first time; `costs` takes minutes | They probe or measure every market live | Wait 10 to 12 minutes (about 125 MB). The answer is kept for 12 hours. |
| A market you expect is missing | A key is missing, or `lab.toml` closes it (`[access]`, `max_cost_to_move`, `testable_only`) | Run `python -m mqlab universes`: it gives the reason for each market. |
| `tcg_cards` fails on Linux | It reads archives with `7z` or `bsdtar` | Install one of them. |
| `--proposer rdagent` fails | It needs WSL2 or Linux and its own setup | `python -m mqlab rdagent setup`, then `rdagent health`. |
| `schedule install` refuses on Windows | The tasks belong to another copy of the lab on this machine | Remove them from that copy, or pass `--force` to point them here. On macOS and Linux nothing is installed by design: add the printed lines with `crontab -e`. |
| `experiments/ledger.jsonl` shows as modified, or new files appear in `experiments/generated/` | `run`, `test` or `submit` rewrote the ledger file from your local ledger and archived the code they judged | `git checkout experiments/ledger.jsonl`. Do not commit either in a pull request. |
| `submit` says the title has already been used | A title can be used once per ledger | Change `title` in `IDEA` for every new idea. |
