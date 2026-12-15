"""Reconcile exact-input Meteora DLMM swap and swap2 legs from resolved instructions."""

from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, Transfer, reject

_PROGRAM = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"
PROGRAMS: frozenset[str] = frozenset({_PROGRAM})
_MEMO = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
_EVENT_AUTHORITY = "D1ZN9Wj1fRSUQfCjhvnu1hqDMT7hzjzBBpi12nVniYD6"

# MeteoraAg/dlmm-sdk, idls/dlmm.json. The two layouts share accounts 0..12.
_SWAP = bytes.fromhex("f8c69e91e17587c8")
_SWAP2 = bytes.fromhex("414b3f4ceb5b5b88")


def _check_layout(ix: Instruction) -> None:
    a = ix.accounts
    discriminator = ix.data[:8]
    if ix.program not in PROGRAMS:
        reject("unsupported_program")
    if discriminator not in {_SWAP, _SWAP2}:
        reject("unsupported_instruction")

    # One or more bin arrays follow the fixed accounts. Only the empty vector
    # of extra transfer-hook slices is supported for swap2.
    if discriminator == _SWAP:
        if len(ix.data) != 24 or len(a) < 16 or a[11:13] != (SPL_LEGACY_ID, SPL_LEGACY_ID):
            reject()
        event_index = 13
    else:
        if ix.data[24:] != bytes(4) or len(a) < 17 or a[13] != _MEMO:
            reject()
        if not all(program in {SPL_LEGACY_ID, SPL_2022_ID} for program in a[11:13]):
            reject()
        event_index = 14
    if a[event_index : event_index + 2] != (_EVENT_AUTHORITY, _PROGRAM) or a[9] != _PROGRAM:
        reject()  # A real host-fee account requires separate fee accounting.
    # Pool, reserves, user token accounts, mints, oracle and authority are distinct.
    identities = (a[0], *a[2:9], a[10])
    reserved = {_PROGRAM, _EVENT_AUTHORITY, _MEMO, SPL_LEGACY_ID, SPL_2022_ID}
    if len(set(identities)) != len(identities) or reserved.intersection(identities):
        reject()
    if a[1] != _PROGRAM and a[1] in reserved.union(identities):
        reject()
    if reserved.union(identities, {a[1]}).intersection(a[event_index + 2 :]):
        reject()
    if ix.depth == 1 and a[10] not in ix.signers:
        reject()


def _check_transfer(ix: Instruction, transfer: Transfer, reserve_index: int, *, incoming: bool) -> None:
    a = ix.accounts
    vault = a[reserve_index]
    mint = a[reserve_index + 4]
    program = a[reserve_index + 9]
    user_account = a[4] if incoming else a[5]
    expected = (user_account, vault, a[10]) if incoming else (vault, user_account, a[0])
    if (transfer.source, transfer.destination, transfer.authority) != expected:
        reject()
    if transfer.mint != mint or transfer.program != program or transfer.depth != ix.depth + 1:
        reject()
    if type(transfer.amount) is not int or not 0 < transfer.amount < 2**64:
        reject()
    # Require each reserve's own movement to match this leg. In a routed
    # swap, the user's intermediate account can finish with a net zero change.
    delta = transfer.amount if incoming else -transfer.amount
    if vault not in ix.persistent_tokens or ix.balances.get(vault) != (mint, transfer.decimals, a[0], delta):
        reject()
    user = ix.balances.get(user_account)
    if user is not None and (user[:2] != (mint, transfer.decimals) or (incoming and user[2] != a[10])):
        reject()


def decode(ix: Instruction) -> Leg:
    """Accept one isolated pair of direct token CPIs with exact vault deltas."""
    _check_layout(ix)
    if len(ix.transfers) != 2:
        reject()
    incoming, outgoing = ix.transfers
    # The recorded DLMM versions emit one or two self-CPI events.
    # Neither token transfer may belong to a nested call or another leg.
    tokens = (incoming.program, outgoing.program)
    calls = (*tokens, _PROGRAM) if ix.data[:8] == _SWAP else (_PROGRAM, *tokens)
    if ix.direct_programs != ix.child_programs or ix.child_programs not in (calls, (*calls, _PROGRAM)):
        reject()
    reserve_in, reserve_out = (2, 3) if incoming.destination == ix.accounts[2] else (3, 2)
    _check_transfer(ix, incoming, reserve_in, incoming=True)
    _check_transfer(ix, outgoing, reserve_out, incoming=False)
    amount_in = int.from_bytes(ix.data[8:16], "little")
    minimum_out = int.from_bytes(ix.data[16:24], "little")
    if incoming.amount != amount_in or outgoing.amount < minimum_out:
        reject()
    return Leg(
        protocol="meteora_dlmm",
        pool=ix.accounts[0],
        input_mint=incoming.mint,
        output_mint=outgoing.mint,
        input_decimals=incoming.decimals,
        output_decimals=outgoing.decimals,
        amount_in=incoming.amount,
        amount_out=outgoing.amount,
    )
