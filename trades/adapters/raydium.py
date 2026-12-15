"""Offline reconciliation of Raydium CPMM and CLMM swaps using classic SPL Token."""

from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, Transfer, reject

_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
_CLMM = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"
_CPMM_AUTHORITY = "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL"
_MEMO = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
PROGRAMS: frozenset[str] = frozenset({_CPMM, _CLMM})

# First eight bytes of SHA-256("global:<instruction name>").
_BASE_INPUT = bytes.fromhex("8fbe5adac41e33de")
_BASE_OUTPUT = bytes.fromhex("37d96256a34ab4ad")
_SWAP = bytes.fromhex("f8c69e91e17587c8")
_SWAP_V2 = bytes.fromhex("2b04ed0b1ac91e62")


def _check_amounts(data: bytes, exact_input: bool, incoming: Transfer, outgoing: Transfer) -> None:
    first = int.from_bytes(data[8:16], "little")
    second = int.from_bytes(data[16:24], "little")
    if exact_input:
        if incoming.amount != first or outgoing.amount < second:
            reject("invalid_amount")
    else:
        # CPMM uses (max_input, amount_out), CLMM uses (amount_out, max_input).
        maximum, specified = (first, second) if data[:8] == _BASE_OUTPUT else (second, first)
        if incoming.amount > maximum or outgoing.amount != specified:
            reject("invalid_amount")


def _check_transfers(ix: Instruction, offset: int, authority: str) -> tuple[Transfer, Transfer]:
    payer = ix.accounts[0]
    user_in, user_out, vault_in, vault_out = ix.accounts[offset : offset + 4]
    if ix.depth == 1 and payer not in ix.signers:
        reject()
    if (
        len(ix.transfers) != 2
        or ix.child_programs != (SPL_LEGACY_ID, SPL_LEGACY_ID)
        or ix.direct_programs != (SPL_LEGACY_ID, SPL_LEGACY_ID)
    ):
        reject()
    incoming, outgoing = ix.transfers
    if incoming.mint == outgoing.mint:
        reject()
    for t in ix.transfers:
        if t.depth != ix.depth + 1 or t.program != SPL_LEGACY_ID or not 0 < t.amount < 2**64:
            reject()
    if (incoming.source, incoming.destination, incoming.authority) != (user_in, vault_in, payer):
        reject()
    if (outgoing.source, outgoing.destination, outgoing.authority) != (vault_out, user_out, authority):
        reject()

    # A temporary WSOL account may be missing and a router may reuse user accounts.
    # Only the pool vaults must reproduce this leg's full deltas in isolation.
    for user, vault, t, delta in (
        (user_in, vault_in, incoming, incoming.amount),
        (user_out, vault_out, outgoing, -outgoing.amount),
    ):
        if vault not in ix.persistent_tokens or ix.balances.get(vault) != (t.mint, t.decimals, authority, delta):
            reject()
        if user in ix.balances and ix.balances[user][:2] != (t.mint, t.decimals):
            reject()
    if user_in in ix.balances and ix.balances[user_in][2] != payer:
        reject()
    return incoming, outgoing


def decode(ix: Instruction) -> Leg:
    """Decode one resolved instruction. No pool-state fetch or signature verification."""
    a, data = ix.accounts, ix.data
    tag = data[:8]
    if ix.program == _CPMM and tag in (_BASE_INPUT, _BASE_OUTPUT):
        if len(data) != 24 or len(a) != 13 or a[1] != _CPMM_AUTHORITY or a[8:10] != (SPL_LEGACY_ID, SPL_LEGACY_ID):
            reject()
        if len(set(a)) != 12 or _CPMM in a:  # The two SPL program accounts intentionally alias.
            reject()
        protocol, pool = "raydium_cpmm", a[3]
        incoming, outgoing = _check_transfers(ix, 4, _CPMM_AUTHORITY)
        if a[10:12] != (incoming.mint, outgoing.mint):
            reject()
        exact_input = tag == _BASE_INPUT
    elif ix.program == _CLMM and tag in (_SWAP, _SWAP_V2):
        if (
            len(data) != 41
            or data[40] not in (0, 1)
            or len(a) < 10
            or a[8] != SPL_LEGACY_ID
            or len(set(a)) != len(a)
            or _CLMM in a
        ):
            reject()
        if any(data[24:40]):  # A nonzero sqrt price limit can allow partial fills.
            reject("unsupported_instruction")
        protocol, pool = "raydium_clmm", a[2]
        incoming, outgoing = _check_transfers(ix, 3, pool)
        if tag == _SWAP_V2:
            if len(a) < 14 or a[9:13] != (SPL_2022_ID, _MEMO, incoming.mint, outgoing.mint):
                reject()
        elif SPL_2022_ID in a or _MEMO in a:
            reject()
        exact_input = bool(data[40])
    else:
        raise ValueError("unsupported_instruction")
    _check_amounts(data, exact_input, incoming, outgoing)
    return Leg(
        protocol,
        pool,
        incoming.mint,
        outgoing.mint,
        incoming.decimals,
        outgoing.decimals,
        incoming.amount,
        outgoing.amount,
    )
