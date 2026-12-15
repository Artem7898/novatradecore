"""Reconcile a single Orca Whirlpool WSOL/USDC leg against its SPL vaults."""

from hashlib import sha256

from trades.adapters.solana import USDC, WSOL
from trades.adapters.solana_instructions import SPL_LEGACY_ID, Instruction, Leg, Transfer, reject

PROGRAMS: frozenset[str] = frozenset({"whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"})
POOL = "Czfq3xZZDmsdGdUyrNLtRhGc47cXcZtLG4crryfu44zE"
_VAULT_A = "EUuUbDcafPrmVTD5M6qoJAoyyNbihBhugADAxRMn5he9"
_VAULT_B = "2WLWEuKDgkDUccTpbwYp1GToYktiSB1cXvreHUwiSUVP"
_ORACLE = "FoKYKtRpD25TKzBMndysKpgPqbj8AdLXjfpYHXn9PGTX"
_MEMO = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
_SWAP = sha256(b"global:swap").digest()[:8]
_SWAP_V2 = sha256(b"global:swap_v2").digest()[:8]


def _supplemental_count(tail: bytes) -> int:
    # Borsh None. A historical encoder wrote three extra zero bytes.
    if tail in (b"\x00", b"\x00\x00\x00\x00"):
        return 0
    # Some(RemainingAccountsInfo), one slice of type SupplementalTickArrays.
    if len(tail) == 7 and tail[:6] == b"\x01\x01\x00\x00\x00\x06" and 1 <= tail[6] <= 3:
        return tail[6]
    reject()


def _accounts(ix: Instruction) -> tuple[str, str, str]:
    """Validate protocol-specific positions and return authority and user token accounts."""
    a = ix.accounts
    if ix.data[:8] == _SWAP:
        if len(ix.data) != 42 or len(a) != 11 or a[0] != SPL_LEGACY_ID:
            reject()
        authority, pool = a[1:3]
        offset = 3
    elif ix.data[:8] == _SWAP_V2:
        if len(a) != 15 + _supplemental_count(ix.data[42:]):
            reject()
        if a[:3] != (SPL_LEGACY_ID, SPL_LEGACY_ID, _MEMO) or a[5:7] != (WSOL, USDC):
            reject()
        authority, pool = a[3:5]
        offset = 7
    else:
        reject("unsupported_instruction")

    user_a, vault_a, user_b, vault_b = a[offset : offset + 4]
    if (pool, vault_a, vault_b, a[offset + 7]) != (POOL, _VAULT_A, _VAULT_B, _ORACLE):
        reject()
    # An inner invocation may use a program-derived signer.
    if ix.inner is None and authority not in ix.signers:
        reject()
    reserved = {SPL_LEGACY_ID, _MEMO, POOL, _VAULT_A, _VAULT_B, _ORACLE, WSOL, USDC, ix.program}
    participants = {authority, user_a, user_b}
    if len(participants) != 3 or reserved & participants:
        reject()
    # Repeating a tick array is legal. Aliasing a vault or user account is not.
    ticks = a[offset + 4 : offset + 7] + a[offset + 8 :]
    if (reserved | participants).intersection(ticks):
        reject()
    return authority, user_a, user_b


def _check_amounts(data: bytes, amount_in: int, amount_out: int) -> None:
    requested = int.from_bytes(data[8:16], "little")
    threshold = int.from_bytes(data[16:24], "little")
    sqrt_limit = int.from_bytes(data[24:40], "little")
    if sqrt_limit and not 4295048016 <= sqrt_limit <= 79226673515401279992447579055:
        reject()
    # A price limit can stop execution early. Actual amounts come from transfers.
    if data[40]:
        if amount_in > requested or amount_out < threshold:
            reject()
    elif amount_out > requested or (not sqrt_limit and amount_out != requested) or amount_in > threshold:
        reject()


def decode(ix: Instruction) -> Leg:
    """Validate a saved invocation. This does not verify the chain or the entire route."""
    if ix.program not in PROGRAMS:
        reject("unsupported_program")
    authority, user_a, user_b = _accounts(ix)
    if ix.data[40] > 1 or ix.data[41] > 1:
        reject()
    if ix.child_programs != (SPL_LEGACY_ID, SPL_LEGACY_ID) or len(ix.transfers) != 2:
        reject()
    first, second = ix.transfers
    for transfer in ix.transfers:
        if type(transfer.amount) is not int or not 0 < transfer.amount < 2**64:
            reject()
    token_a = (user_a, _VAULT_A, WSOL, 9)
    token_b = (user_b, _VAULT_B, USDC, 6)
    incoming, outgoing = (token_a, token_b) if ix.data[41] else (token_b, token_a)
    payer, deposit, mint_in, decimals_in = incoming
    recipient, withdrawal, mint_out, decimals_out = outgoing
    depth = ix.depth + 1
    if first != Transfer(payer, deposit, authority, mint_in, decimals_in, first.amount, SPL_LEGACY_ID, depth):
        reject()
    if second != Transfer(withdrawal, recipient, POOL, mint_out, decimals_out, second.amount, SPL_LEGACY_ID, depth):
        reject()
    if not {_VAULT_A, _VAULT_B} <= ix.persistent_tokens:
        reject()
    if ix.balances.get(deposit) != (mint_in, decimals_in, POOL, first.amount):
        reject()
    if ix.balances.get(withdrawal) != (mint_out, decimals_out, POOL, -second.amount):
        reject()
    _check_amounts(ix.data, first.amount, second.amount)
    return Leg("orca_whirlpools", POOL, mint_in, mint_out, decimals_in, decimals_out, first.amount, second.amount)
