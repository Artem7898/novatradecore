# Jupiter v6 route reconciliation

The decoder reads a successful raw JSON Solana transaction, resolves lookup-table
addresses and follows the CPI subtree rooted at a Jupiter v6 exact-input instruction.
Its result is a single route. The `pool` field contains the Jupiter program ID
`JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4`. Individual pool swaps are
reported separately by the DEX adapters. Adding them to the route would double-count volume.

## Replay a saved public transaction

Run from the repository root with Python 3.12 or 3.13.

```bash
python -m trades.solana_verify --file tests/fixtures/solana/jupiter_route.json
python -m pytest tests/test_jupiter.py --no-cov
```

Offline replay does not establish finality. The fixtures contain mainnet-beta
transaction results with raw JSON instructions, transaction signatures, slots,
token balances and inner calls. For an independent check, query Solana RPC
`getTransaction` with the first signature in the file, `encoding=json`,
`commitment=finalized` and `maxSupportedTransactionVersion=0`. Older transactions
may require an archive RPC.

| Fixture under tests/fixtures/solana | Slot | Jupiter call | Raw user debit | Raw user credit |
|---|---:|---|---:|---:|
| jupiter_route.json | 425700000 | route | 308333576 | 4740135125 |
| jupiter_shared_accounts_route.json | 481914831 | shared_accounts_route | 119307 | 969171587 |
| jupiter_route_v2.json | 481914836 | route_v2 | 300000000 | 8219265958598 |
| jupiter_shared_accounts_route_v2.json | 415700000 | shared_accounts_route_v2 | 100000 | 6095481 |
| meteora_swap2.json | 481200000 | route_v2 via CPI | 497750000 | 8816456 |

The first and fourth snapshots were extracted from finalized `getBlock` responses
with the block slot and timestamp attached. The second and third came directly
from `getTransaction`. The fifth reuses the Meteora fixture. Full mints and
decimal counts for every row are asserted in [the replay tests](../tests/test_jupiter.py).

## Checks and limits

The adapter checks the Anchor discriminator, fixed account prefix, signer, event
authority, shared authority PDA, Borsh plan length and the order of direct DEX
calls. Legacy weights are percentages and v2 weights are basis points. Outgoing
weights must sum to 100% at each node. Each split permits one atomic unit of
rounding. Intermediate accounts must reconcile to zero across swaps.

The reported output is the actual SPL credit. For the split route at slot
415700000, the user pays 99900 plus a 100-unit input fee. The decoder reports
100000 once. In the nested route at slot 481200000, another instruction spends
the proceeds immediately. The decoder counts the 8816456-unit credit inside
Jupiter even though the user's final token balance returns to zero.

Only the fixed swap layouts listed in [the adapter](../trades/adapters/jupiter.py)
are accepted. The supported subset assumes at most 32 acyclic steps, a transaction
signer controlling the user accounts, one debit and one credit per DEX call
or the supported PumpSwap buy with a second fee debit. Only WSOL endpoints can
lack both pre- and post-token metadata. The opposite side must still identify
the token. The adapter checks net movements against transaction balances except
for endpoints of nested calls. It cannot attribute other activity on reused
vaults or intermediate accounts. Exact-output, token-ledger, delegated,
cyclic, transfer-hook and unknown swap layouts are outside this scope.
The aggregate decoder does not independently validate pool pricing or execute swaps.

The separate fixture `meteora_dlmm_orca.json` includes a Jupiter output-fee
self-transfer. This layout is excluded from aggregate route decoding. Its
supported pool calls can still be inspected individually.
