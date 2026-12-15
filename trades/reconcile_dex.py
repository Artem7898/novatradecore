"""Reconcile a saved array of Ethereum USDC/WETH Swap logs offline."""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Never, TypeGuard, cast

from trades.services.reconcile_dex import canonical_json, metadata, reconcile

MAX_BYTES = 16 * 1024 * 1024
MAX_LOGS = 10_000


def _read(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("file too large")
    return data


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _reject_number(_: str) -> Never:
    raise ValueError("only JSON integer numbers are supported")


def _parse(data: bytes) -> object:
    return json.loads(
        data.decode("utf-8"),
        parse_float=_reject_number,
        parse_constant=_reject_number,
        object_pairs_hook=_unique_object,
    )


def _is_array(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def _verify_manifest(path: Path, filename: str, data: bytes) -> str:
    manifest = _object(_parse(_read(path)))
    files = _object(manifest.pop("files", None))
    expected = {**metadata(), "source_kind": "synthetic", "chain_verified": False}
    # JSON comparison distinguishes integer fields from booleans, including nested metadata.
    if canonical_json(manifest) != canonical_json(expected):
        raise ValueError("manifest metadata mismatch")
    entry = _object(files.get(filename))
    if entry.get("sha256") != hashlib.sha256(data).hexdigest():
        raise ValueError("file digest mismatch")
    digest = entry.get("report_sha256")
    if not isinstance(digest, str):
        raise ValueError("missing expected report digest")
    return digest


def main(argv: list[str] | None = None) -> int:
    """Print one canonical report. Invalid input and unresolved events fail separately."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", type=Path, help="UTF-8 JSON array of 1 to 10,000 logs (up to 16 MiB)")
    parser.add_argument("--manifest", type=Path, help="verify synthetic metadata and SHA-256 of the input file")
    parser.add_argument("--require-api", action="store_true", help="return 3 for a clean but API-incompatible report")
    args = parser.parse_args(argv)
    try:
        data = _read(args.input)
        logs = _parse(data)
        if not _is_array(logs) or not 1 <= len(logs) <= MAX_LOGS:
            raise ValueError("invalid array size")
    except (OSError, ValueError, RecursionError):
        parser.error("expected a UTF-8 JSON array within limits, with unique object keys and integer numbers only")
    if args.manifest is not None:
        try:
            reference = _verify_manifest(args.manifest, args.input.name, data)
        except (OSError, ValueError, RecursionError):
            parser.error("invalid synthetic manifest, metadata or SHA-256")
    else:
        reference = None
    source = "synthetic" if reference is not None else "unverified"
    try:
        report = reconcile(logs, source_kind=source)
    except RecursionError:
        parser.error("JSON nesting is too deep")
    if reference is not None and report["report_sha256"] != reference:
        parser.error("report does not match the synthetic manifest")
    print(canonical_json(report))
    if not report["ok"]:
        return 1
    return 3 if args.require_api and not report["api_compatible"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
