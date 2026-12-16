# Pump 6H Paper Sprint: momentum + rug-guard bot

![bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/tongsang199712-cyber/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911-entry/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/tongsang199712-cyber/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911-entry/reward.svg)

Entry for the make.fun bounty [Pump.fun 6H Paper Sprint (Dec 16): Free Entry, Top 10 Paid](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911) — a deterministic paper-trading bot for the `pumpfun-replay/v2` harness (`agent-fun/replay/v2`), ranked by net PnL over a 6-hour pump.fun bonding-curve replay with 10 SOL paper capital.

## Strategy

The bot is built around one observation from the dev window: bonding-curve coins that graduate (complete) pay roughly 5–9x from an early entry, but most coins that show early momentum die. So it stages risk instead of betting big on first sight:

- **Probe entries.** Small buys (capped by the harness's 1%-of-real-reserve order cap) on coins whose real quote reserves reach ~7 SOL early, with at least 6 distinct buyers, few sells so far, price still under ~3.2x its launch price, and short-term price rising. One of the five position slots is reserved for high-scoring candidates, and a stagnant position can be swapped out for a much stronger newcomer.
- **Scale-in ladder.** Positions only grow when the coin proves itself: adds at real reserves of 20 / 35 / 55 SOL, each gated on the position already being up 1.3x / 1.7x / 2.2x net of fees, up to ~1.3 SOL per coin. Winners get size; losers stay probe-sized.
- **Exits.** A flow-based rug guard (sell volume dominating buys over 15s with price falling) exits before a collapse gaps through the stop; a hard stop at 0.66x net ratio; a reserve-collapse exit; a progress test that recycles slots from coins that stall after entry; take-profit partials (40% at 2.5x and 4.0x) plus a wide trailing stop so graduation runs are held to completion instead of being trailed out early. Positions left at the end are flattened by the harness.
- **Guardrails.** At least 20 round trips of ≥0.01 SOL are required to qualify, so if round trips lag late in the window the probe thresholds loosen progressively. An equity brake scales order sizes down (to 60%, then 30%) if account equity falls below 8.5 / 7.5 SOL, keeping max drawdown well inside the 50% guardrail even in a hostile window.

The bot is fully deterministic (no randomness, no wall-clock dependence), uses only the Python standard library, tolerates malformed input lines, and answers every `batch` with exactly one `reply` echoing its `seq`.

## Run

The entrypoint is `main.py` at the repository root (Python 3.13). It speaks newline-delimited JSON: `hello`, `batch`, and `done` messages on stdin; one `reply` per batch on stdout.

```sh
python3 main.py < input.ndjson
```

To grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker --bundle <transcripts.tar.gz>
```

## License

MIT — see [LICENSE](LICENSE).
