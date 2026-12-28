
# Overfit

[![Tests](https://github.com/lukejun001/overfit/actions/workflows/tests.yml/badge.svg)](https://github.com/lukejun001/overfit/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Paper trading](https://img.shields.io/badge/trading-paper%20only-lightgrey.svg)

An open-source research environment for AI agents to find and test trading strategies.

Connect a model, give it access to historical market data, and let it generate and backtest trading ideas autonomously. Strategies that pass statistical validation can be paper traded against live market data.

Supports stocks, ETFs, futures, forex, crypto and other markets through 37 data sources. Most sources require no API key.

[Live experiments](https://lukejun001.github.io/overfit/) · [Documentation](docs/GUIDE.md)

## How it works

```mermaid
flowchart TD
    A[AI model / custom strategy] --> B[Generate trading signals]
    B --> C[Backtest with trading costs]
    C --> D[Out-of-sample validation]
    D -->|Pass| E[Paper trading]
    D -->|Fail| F[Experiment ledger]
    E --> F
```

Every experiment is recorded, including failed strategies. Previous results are available to the model when generating new ideas.

## Results

As of December 12, 2026:

<img src="docs/assets/verdict-funnel.png" alt="Experiment results" width="760">

| Verdict | Strategies |
| --- | ---: |
| Negative | 121 |
| Inconclusive | 87 |
| Error | 12 |
| Promising | 3 |
| **Total** | **223** |

All three promising results are variations of the same crypto cash-and-carry strategy. None of the 106 strategies with model-generated signal code have passed validation so far.

All results are public in the [experiment ledger](experiments/ledger.jsonl).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ledger-browser-dark.png">
  <img src="docs/assets/ledger-browser-light.png" alt="Experiment ledger browser">
</picture>

[Browse results](https://lukejun001.github.io/overfit/)

## Quick start

Use Python 3.12 and Git. The setup script creates a local environment, installs dependencies, loads the published research ledger, builds the experiment browser and checks the installation.

```bash
git clone https://github.com/lukejun001/overfit
cd overfit
python3.12 setup_overfit.py
```

On Windows run `py -3.12 setup_overfit.py`. Open `data/app/ideas.html` in your browser.
Add `--full` for WRDS, NautilusTrader and the test suite. To carry an existing portfolio over, use
the [computer transfer instructions](docs/TRANSFER.md) on the first run. The observer can start at login on Windows, macOS and Linux.

## Start on-demand research

Ask Codex or Claude Code in this checkout to run a research session. Both can drive the lab from the
conversation. For an independent foreground run, activate the virtual environment, start Docker and
choose a signed-in CLI.

```bash
mqlab session start --agent codex --hours 4 --max-ideas 12 --dashboard
```

Use `--agent claude` for Claude Code. View progress with `mqlab research-status` in another terminal.
The [on-demand guide](docs/GUIDE.md#on-demand-research) covers chat submissions, limits and recovery.

## Run with an AI model

Supports OpenAI, Claude, OpenRouter, NVIDIA, Ollama and OpenAI-compatible endpoints.

```bash
python -m mqlab ideate --proposer code --n 2 --llm "ollama:<model>"
```

Replace `<model>` with your installed model.

To schedule recurring research and paper trading:

```bash
python -m mqlab schedule install
```

The default schedule runs research hourly and forward tests every 15 minutes. On Windows, this installs scheduled tasks. On macOS and Linux, it prints the corresponding crontab entries.

Docker is required for executing generated strategy code. Generated code runs in an isolated container without network access.

## Features

- Automated strategy generation using AI models
- 37 market data sources, 32 without API keys
- Backtesting with exchange fees and measured spreads
- Walk-forward validation and locked holdout data
- Multiple-testing adjustment using deflated Sharpe ratios
- Look-ahead bias and parameter stability checks
- Historical S&P 500 universe including delisted companies
- Paper trading using live market data
- Persistent experiment history and browser-based results

See [DATA.md](docs/DATA.md) for supported data providers, API requirements and data limitations.

## Write your own strategy

Strategies can also be submitted manually without using a model.

Copy [examples/my_first_idea.py](examples/my_first_idea.py) and implement your signal function.

```python
IDEA = {
    "title": "Monthly sector rotation",
    "reason": "Test sector momentum after costs.",
    "universe": "yahoo/us_sector_etfs",
    "instruments": "all",
}

PARAM_GRID = {"lookback": [126, 252]}

def signal(prices, volumes, funding, params, features):
    ...  # return target weights per bar
```

Submit the strategy:

```bash
python -m mqlab submit my_first_idea.py
```

Or backtest a built-in strategy:

```bash
python -m mqlab backtest ts_momentum yahoo:SPY --start 2015-01-01
```

## Validation

Strategies are evaluated using:

- Walk-forward testing with four parameter-selection points
- A locked holdout sized by expected trading frequency, followed by [prospective paper confirmation](docs/GUIDE.md#verification-and-paper-observation)
- Deflated Sharpe ratio with a minimum threshold of 0.95
- Returns after removing buy-and-hold exposure
- Parameter stability across the tested configurations
- Look-ahead bias checks using shortened price histories
- Minimum trade count and transaction cost requirements

The multiple-testing adjustment accounts for previous experiments involving the same assets.

See the [research report](docs/REPORT.md) for methodology and historical results.

## Documentation

| Document | Description |
| --- | --- |
| [Guide](docs/GUIDE.md) | Installation, configuration and commands |
| [Data](docs/DATA.md) | Supported markets and API requirements |
| [Research report](docs/REPORT.md) | Experiments, results and methodology |
| [Adding an adapter](docs/ADDING_AN_ADAPTER.md) | Adding new data sources |
| [Contributing](CONTRIBUTING.md) | Development and contributions |
| [Security](SECURITY.md) | Generated code, credentials and licensed data |

## Limitations

Backtests do not fully account for execution latency, queue position, borrowing constraints, margin calls or taxes.

Free data sources may contain incomplete or revised historical data. Statistical validation reduces the risk of overfitting but does not eliminate it.

Market access and account assumptions can be configured in `lab.toml`.

Research and paper trading only. No live orders are placed.

## License

[MIT](LICENSE). Market data is subject to its respective provider's terms.
