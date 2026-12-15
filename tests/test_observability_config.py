"""Catch metric naming drift without needing a running monitoring stack."""

import json
import re
from pathlib import Path

from trades.telemetry import metrics_text

_CONFIG = Path(__file__).resolve().parents[1] / "infra" / "observability"


def test_dashboard_and_rule_queries_use_exported_metrics() -> None:
    alerts = (_CONFIG / "alerts.yml").read_text(encoding="utf-8")
    dashboard = json.loads((_CONFIG / "grafana.json").read_text(encoding="utf-8"))
    panels = dashboard["panels"]
    assert panels and len({panel["id"] for panel in panels}) == len(panels)
    queries = [target["expr"] for panel in panels for target in panel["targets"]]
    assert queries
    expressions = "\n".join([alerts, *queries])
    exported = set(re.findall(r"^(novatrade_\w+)", metrics_text(), re.MULTILINE))
    required = set(re.findall(r"\bnovatrade_\w+", expressions))
    assert required and required <= exported
    recordings = set(re.findall(r"- record: (nova:[\w:]+)", alerts))
    references = set(re.findall(r"\bnova:[\w:]+", "\n".join(queries)))
    assert references and references <= recordings
