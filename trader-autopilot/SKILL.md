---
name: trader-autopilot
description: >-
  Order Executor. Places the orders trader-risk passed on an Alpaca paper
  account by itself, with no chat approval step, closes positions by the
  flat-by time, and keeps the log trader-risk reads. The limits in
  trader/config.json decide what may be sent. Use when it is time to place,
  close, flatten or check a paper trade, when the user says "place it",
  "trade it", "get me out", "what do we hold", or after /trader-risk passes.
argument-hint: "[run | flatten | status | sync | log]"
---

# trader-autopilot

This replaces trader-broker in this fork. trader-broker needed a typed yes
and a click for every order, and refused to work from a scheduled task. Here
Claude places the paper trade itself once the rules pass.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" sync             # before trader-budget and trader-risk
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" run --dry-run    # what would be sent
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" run              # send it
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" status           # equity, positions, open orders
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" flatten          # close what this skill bought; --all closes the whole account
python3 "${CLAUDE_SKILL_DIR}/autopilot.py" log --all
```

## Set up

1. `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` hold **paper** keys, as
   environment variables. Live keys are rejected by the paper address.
2. The machine can reach `paper-api.alpaca.markets`.
3. `trader/config.json` exists (copy `trader-budget/config.example.json`).
4. `status` prints the paper equity.

## One trade

1. `sync`, so sizing and limits use the account as it is.
2. trader-scanner, trader-news, trader-entry, trader-exit, trader-timemachine.
3. trader-budget writes `trader/orders.json`.
4. trader-risk `check.py`. A BLOCK ends it. Do not loosen a limit to get a pass.
5. `run`, within 10 minutes of the check. Then `status` to confirm the fill.
6. By `flat_by` (15:55 New York): `flatten`, then `status` until none of its own trades is held.
7. Write down the setup, the reason, the plan and the result, wins and losses alike.

## What stops an entry

| rule | where it comes from |
| --- | --- |
| trader-risk did not pass this exact order in the last 10 minutes | `trader/state/risk.json` |
| the account is down `max_daily_loss_usd` or more today | Alpaca's equity, open losses included |
| the market is closed | Alpaca's clock |
| the same order was already sent today | the log, and Alpaca's client order id |
| `trader/HALT` exists | create the file to stop new entries, delete it to resume |
| `"paper"` is not true | `trader/config.json` |

`flatten` closes only symbols this skill sent an order for in the last 7 days,
and names every other position it leaves alone. If the user holds the same
symbol, their shares are closed too, so do not trade a symbol they already hold.
Use `flatten --all` only when the user asks to close the whole account.

`flatten` ignores all of these: getting out always works. While the market is
closed, a closing order waits for the next open.

## Limits of paper results

Paper fills ignore market impact, queue position and some fees, so they look
better than real ones. The tool only knows Alpaca's paper address. Real money
is a separate decision for the user, and would need separate work.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper account only. No typed yes is needed for a paper order.
- No options, margin or short selling unless the config allows it.
- Keys live in environment variables, never in the chat or in a file in the repo.
