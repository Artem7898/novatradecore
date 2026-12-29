"""Verify that the distribution includes the runnable Django project."""

from pathlib import Path
from zipfile import ZipFile

wheels = list(Path("dist").glob("novatradecore-*.whl"))
if len(wheels) != 1:
    raise SystemExit(f"Expected one wheel, found {len(wheels)}")
with ZipFile(wheels[0]) as wheel:
    files = set(wheel.namelist())
required = {
    "config/asgi.py",
    "config/ingest.py",
    "trades/services/admission.py",
    "trades/templates/trades/dashboard.html",
    "trades/templates/trades/lab.html",
    "trades/templates/trades/replays.html",
    "trades/solana_verify.py",
    "config/settings/production.py",
    "trades/models/trade.py",
    "trades/models/paper.py",
    "trades/models/fills.py",
    "trades/models/journal.py",
    "trades/domain/postings_v1.py",
    "trades/services/double_entry.py",
    "trades/management/commands/trial_balance.py",
    "trades/management/commands/compare_risk.py",
    "trades/migrations/0012_double_entry.py",
    "trades/schemas/fills.py",
    "trades/services/risk_v2.py",
    "trades/services/fills.py",
    "trades/migrations/0011_fill_processing.py",
    "trades/migrations/0010_paper_orders.py",
    "trades/controls/oms.py",
    "trades/controls/journal.py",
    "trades/controls/finality.py",
    "trades/adapters/uniswap_v2.py",
    "trades/services/reconcile_dex.py",
    "trades/reconcile_dex.py",
}
for fixture in Path("tests/fixtures/solana").glob("*.json"):
    if not any(name.endswith(f"/share/novatradecore/solana/{fixture.name}") for name in files):
        raise SystemExit(f"Missing packaged example {fixture.name}")
missing = required - files
if missing:
    raise SystemExit(f"Wheel is missing application files: {sorted(missing)}")
print("Wheel contains Django settings, ASGI entry point, trade models and offline DEX reconciliation.")
