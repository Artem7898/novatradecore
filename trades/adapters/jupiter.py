"""Jupiter v6 exact-in routes, reconciled at the user's token accounts."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256

from trades.adapters.solana import WSOL
from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, Transfer, reject

_PROGRAM = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"
PROGRAMS: frozenset[str] = frozenset({_PROGRAM})
_EVENT = "D8cy77BBepLMngZx6ZukaTff5hCt1HrWyKk3Hnd9oitf"
# findProgramAddressSync([b"authority", bytes([id])], Jupiter v6), ids 0..15.
_AUTHORITIES = (
    "GGztQqQ6pCPaJQnNpXBgELr5cs3WwDakRbh1iEMzjgSJ",
    "2MFoS3MPtvyQ4Wh4M9pdfPjz6UhVoNbFbGJAskCPCj3h",
    "BQ72nSv9f3PRyRKCBnHLVrerrv37CYTHm5h3s9VSGQDV",
    "6U91aKa8pmMxkJwBCfPTmUEfZi6dHe7DcFq2ALvB2tbB",
    "4xDsmeTWPNjgSVSS1VTfzFq3iHZhp77ffPkAmkZkdu71",
    "CapuXNQoDviLvU1PxFiizLgPNQCxrsag1uMeyk6zLVps",
    "9nnLbotNTcUhvbrsA6Mdkx45Sm82G35zo28AqUvjExn8",
    "6LXutJvKUw8Q5ue2gCgKHQdAN4suWW8awzFVC6XCguFx",
    "HFqp6ErWHY6Uzhj8rFyjYuDya2mXUpYEk8VW75K9PSiY",
    "DSN3j1ykL3obAVNv7ZX49VsFCPe4LqzxHnmtLiPwY6xg",
    "69yhtoJR4JYPPABZcSNkzuqbaFbwHsCkja1sP1Q2aVT5",
    "HU23r7UoZbqTUuh3vA7emAGztFtqwTeVips789vqxxBw",
    "3LoAYHuSd7Gh8d7RTFnhvYtiTiefdZ5ByamU42vkzd76",
    "3CgvbiM3op4vjrrjH2zcrQUwsqh5veNVRjFCB9N6sRoD",
    "GP8StUXNYSZjPikyRsvkTbvRV1GBxMErb59cpeCJnDf1",
    "7iWnBRRhBCiNXXPhqiGzvvBkKrvFSWqqmxRyu9VyYBxE",
)
_TAGS = {
    sha256(f"global:{name}".encode()).digest()[:8]: (name.startswith("shared"), name.endswith("_v2"))
    for name in ("route", "shared_accounts_route", "route_v2", "shared_accounts_route_v2")
}
_ORCA = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"
_DLMM = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"
# Borsh Swap tag -> (program, number of bytes following the tag).
_SWAPS = {
    17: (_ORCA, 1),
    26: ("CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK", 0),
    38: (_DLMM, 0),
    47: (_ORCA, 2),  # no remaining accounts info
    75: (_DLMM, 4),  # empty remaining account slices
    105: ("675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8", 0),
    193: ("pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA", 1),
    205: ("BiSoNHVpsVZW2F7rx2eQ59yQwKxzU5NvBcmKshCSUypi", 1),
}


@dataclass(frozen=True)
class _Step:
    tag: int
    program: str
    source: int
    target: int
    bps: int


def _plan(data: bytes, v2: bool) -> tuple[int, list[_Step]]:
    # Legacy arguments end in (u64, u64, u16, u8). V2 puts (u64, u64, u16, u16, u16) first.
    args, plan = (data[:22], data[22:]) if v2 else (data[-19:], data[:-19])
    count = int.from_bytes(plan[:4], "little")
    if not 1 <= count <= 32 or int.from_bytes(args[16:18], "little") > 10_000:
        reject()
    amount = int.from_bytes(args[:8], "little")
    if not amount or (v2 and int.from_bytes(args[18:20], "little") > 10_000):
        reject()
    pos = 4
    steps: list[_Step] = []
    totals: Counter[int] = Counter()
    available = {0}
    unit = 10_000 if v2 else 100
    for _ in range(count):
        if pos >= len(plan):
            reject()
        tag = plan[pos]
        if tag not in _SWAPS:
            reject("unsupported_instruction")
        program, size = _SWAPS[tag]
        extra = plan[pos + 1 : pos + 1 + size]
        start = pos + 1 + size
        pos = start + (4 if v2 else 3)
        if pos > len(plan) or (extra and (extra[0] > 1 or any(extra[1:]))) or (tag == 75 and any(extra)):
            reject()
        share = int.from_bytes(plan[start : pos - 2], "little")
        src, dst = plan[pos - 2 : pos]
        if not share or src not in available or dst == src or not 0 < dst <= count or dst in totals:
            reject()
        totals[src] += share
        available.add(dst)
        steps.append(_Step(tag, program, src, dst, share * (10_000 // unit)))
    if pos != len(plan) or set(totals.values()) != {unit} or available - totals.keys() != {count}:
        reject()
    return amount, steps


def _check_swaps(ix: Instruction, steps: list[_Step], owner: str, source: str, target: str) -> None:
    """Bind the plan's token indices to named SPL accounts and reconcile intermediate balances."""
    dex = tuple(p for p in ix.direct_programs if p not in (SPL_LEGACY_ID, SPL_2022_ID, _PROGRAM))
    if dex != tuple(step.program for step in steps) or _PROGRAM not in ix.direct_programs:
        reject()
    nodes = {0: source, len(steps): target}
    changes: Counter[str] = Counter()
    swaps = [t for t in ix.transfers if t.depth == ix.depth + 2]
    pos = 0
    allocations: list[tuple[str, int, int]] = []
    for step in steps:
        # The supported PumpSwap buy layout also pays a separate input-token fee.
        size = 3 if step.tag == 193 else 2
        group = swaps[pos : pos + size]
        pos += size
        outgoing = [t for t in group if t.authority == owner]
        incoming = [t for t in group if t.authority != owner]
        if len(outgoing) != size - 1 or len(incoming) != 1:
            reject()
        credit = incoming[0]
        if nodes.setdefault(step.target, credit.destination) != credit.destination:
            reject()
        for debit in outgoing:
            if nodes[step.source] != debit.source or debit.mint == credit.mint:
                reject()
            changes[debit.source] -= debit.amount
        changes[credit.destination] += credit.amount
        allocations.append((nodes[step.source], sum(t.amount for t in outgoing), step.bps))
    if pos != len(swaps) or len(set(nodes.values())) != len(nodes):
        reject()
    spent: Counter[str] = Counter()
    for address, value, _ in allocations:
        spent[address] += value
    for address, value, bps in allocations:
        if abs(value * 10_000 - spent[address] * bps) > 10_000:
            reject()
    for account in nodes.values():
        if account not in (source, target) and changes[account]:
            reject()
        if account in ix.balances and ix.balances[account][2] != owner:
            reject()


def _endpoint(transfers: list[Transfer], mint: str | None, program: str) -> tuple[str, int, int]:
    if not transfers:
        reject()
    first = transfers[0]
    if mint is not None and first.mint != mint:
        reject()
    if any((t.mint, t.decimals, t.program) != (first.mint, first.decimals, program) for t in transfers):
        reject()
    total = sum(t.amount for t in transfers)
    if total >= 2**64:
        reject()
    return first.mint, first.decimals, total


def decode(ix: Instruction) -> Leg:
    """Return one aggregate route. The pool field denotes Jupiter's program ID."""
    if ix.program not in PROGRAMS:
        reject("unsupported_program")
    if ix.data[:8] not in _TAGS:
        reject("unsupported_instruction")
    shared, v2 = _TAGS[ix.data[:8]]
    a = ix.accounts
    prefix = (12 if v2 else 13) if shared else (10 if v2 else 9)
    if len(a) <= prefix or a[prefix - 2 : prefix] != (_EVENT, _PROGRAM) or len(ix.data) < 10:
        reject()
    amount, steps = _plan(ix.data[9 if shared else 8 :], v2)
    if any(step.program not in a[prefix:] for step in steps):
        reject()
    if shared:
        authority, user, src, vault_in, vault_out, dst, mint_in, mint_out = a[0:8] if v2 else a[1:9]
        if ix.data[8] >= len(_AUTHORITIES) or authority != _AUTHORITIES[ix.data[8]]:
            reject()
        if len({src, dst, vault_in, vault_out}) != 4 or (not v2 and a[10] not in (_PROGRAM, SPL_2022_ID)):
            reject()
        tokens = a[8:10] if v2 else (a[0], a[0])
    else:
        if v2:
            user, src, dst, mint_in, mint_out = a[:5]
            tokens = a[5:7]
        else:
            user, src, dst = a[1:4]
            mint_in, mint_out = None, a[5]
            tokens = (a[0], a[0])
            if a[4] != _PROGRAM:
                reject()
        authority, vault_in, vault_out = user, src, dst
    if user not in ix.signers or src == dst or any(p not in (SPL_LEGACY_ID, SPL_2022_ID) for p in tokens):
        reject()
    movements: Counter[str] = Counter()
    for t in ix.transfers:
        if not 0 < t.amount < 2**64 or t.source == t.destination:
            reject()
        if t.source in ix.balances and ix.balances[t.source][2] != t.authority:
            reject()
        movements[t.source] -= t.amount
        movements[t.destination] += t.amount
        if t.depth not in (ix.depth + 1, ix.depth + 2) or t.source == dst or t.destination == src:
            reject()
        if t.source not in a or t.destination not in a or t.authority not in a:
            reject()
        for address in (t.source, t.destination):
            if address not in ix.balances and (address not in (src, dst) or t.mint != WSOL):
                reject()
            if address in ix.balances and ix.balances[address][:2] != (t.mint, t.decimals):
                reject()
        if t.depth == ix.depth + 1:
            if not shared or (t.source, t.destination, t.authority) not in (
                (src, vault_in, user),
                (vault_out, dst, authority),
            ):
                reject()
        elif shared and (t.source == src or t.destination == dst):
            reject()
    # A parent invoking Jupiter may fund or consume the endpoints in sibling CPIs.
    for address, delta in movements.items():
        if ix.depth > 1 and address in (src, dst):
            continue
        if address in ix.balances and ix.balances[address][3] != delta:
            reject()
    _check_swaps(ix, steps, authority, vault_in, vault_out)
    debits = [t for t in ix.transfers if t.source == src]
    credits = [t for t in ix.transfers if t.destination == dst]
    incoming, di, paid = _endpoint(debits, mint_in, tokens[0])
    outgoing, do, received = _endpoint(credits, mint_out, tokens[1])
    if paid != amount or incoming == outgoing or any(t.authority != user for t in debits):
        reject()
    if any(account in ix.balances and ix.balances[account][2] != user for account in (src, dst)):
        reject()
    return Leg("jupiter_v6", _PROGRAM, incoming, outgoing, di, do, paid, received)
