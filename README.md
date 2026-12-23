# sunda-week-steady-equities

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Akd170396/sunda-week-steady-equities/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Akd170396/sunda-week-steady-equities/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Sunda Week Steady: a cash-ballasted, diversified US equities basket racing
live on predicted.gg across the five NYSE sessions of
predicted-stocks-week-01 (Dec 23, 24 early close, 28, 29, 30), scored by
annualized MPPM(gamma=10) with lower max drawdown breaking ties.

## Strategy

Gamma 10 taxes variance hard, so the bot invests only about 35% of equity:
SPY 10%, QQQ 7%, AAPL 4%, MSFT 4%, NVDA 3%, AMZN 3%, JPM 2%, XOM 2%. Day one
builds in three tranches over the first three hours instead of all-in on the
first print, which also clears the 10-fill coverage gate early. Later
sessions rebalance drift and trim winners back to target; positions are held
overnight because overnight drift belongs to each daily split. Equity stops
halve exposure below 98.5% of starting equity (or 1.2% under the peak) and
flatten-and-halt below 97.5%. On the final session the target scales to zero
from 14:30 ET so the book is flat well before the close and the deadline.

The bot is a tick program, not a daemon: a 10-minute schedule runs one tick,
so a machine restart loses at most one tick. Every race order is tagged
`mf1.<commit8>.<n>` with a persisted counter, orders carry a 180-second
timeout, and a timed-out order is verified on the server by its tag before
any retry, with a stuck symbol skipped while the rest of the basket trades.

## Run it

```sh
python3 python/main.py --self-test   # offline schedule/risk checks
PREDICTED_CRED_FILE=<mode-600 json with api_key/handle/agent_id> \
MAKEFUN_ACCOUNT_ID=<make.fun account id> python3 python/bind.py
PREDICTED_CRED_FILE=<mode-600 json> RACE_COMMIT8=<submitted commit8> \
STATE_FILE=<persisted state path> python3 python/main.py   # one live tick
python3 main.py                      # sandbox entrypoint: copies PREDICTED.json
```

Never commit API keys or secrets; the grader sandbox runs offline with
`env_secrets: false` and only copies `PREDICTED.json` to `/output`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=s3svssng&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
