"""The Grafana replay stub's alerting_rules_read operation=list (mcp-grafana v2.3.0)."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from karto.config import build_runtime
from karto.stubs.fixtures import register_grafana
from test_graph_path import ROOT

# alertRuleSummary fields a Grafana-managed list fills for the demo rules.
SUMMARY_KEYS = {
    "uid", "title", "state", "health", "folder_uid", "rule_group",
    "last_evaluation", "labels", "annotations",
}


def _list(**args):
    mcp = FastMCP("grafana-fixtures")
    register_grafana(mcp)

    async def call():
        async with Client(mcp) as client:
            result = await client.call_tool(
                "alerting_rules_read", {"operation": "list", **args}
            )
            assert result.structured_content is None
            [block] = result.content
            return json.loads(block.text)

    return asyncio.run(call())


def test_list_returns_both_rules_as_summaries_without_instances():
    rows = _list()
    assert [r["title"] for r in rows] == ["CheckoutHigh5xx", "PrometheusConfigReloadFailed"]
    assert [r["uid"] for r in rows] == ["checkout-high-5xx", "prometheus-config-reload"]
    for row in rows:
        assert set(row) == SUMMARY_KEYS
        assert row["state"] == "firing"
        # Rule labels only: no instance labels (namespace, pod), no activeAt.
        assert set(row["labels"]) == {"severity", "team"}


@pytest.mark.parametrize(
    "args,titles",
    [
        ({"states": ["firing"]}, ["CheckoutHigh5xx", "PrometheusConfigReloadFailed"]),
        ({"states": ["normal"]}, None),
        ({"search_rule_name": "checkout"}, ["CheckoutHigh5xx"]),
        ({"label_selectors": ['{team="shop", severity=~"crit.*"}']}, ["CheckoutHigh5xx"]),
        ({"label_selectors": ['{namespace="shop"}']}, None),  # rule labels only
        ({"label_selectors": ["{team=shop}"]}, ["CheckoutHigh5xx"]),  # bare value
        # A comma inside a quoted value is part of the value: both rules stay.
        ({"label_selectors": ['{team!="absent,team"}']}, ["CheckoutHigh5xx", "PrometheusConfigReloadFailed"]),
        ({"label_selectors": ['{team="sh\\"op"}']}, None),  # escaped quote decoded
        ({"matchers": ['namespace="shop"', 'pod="checkout-7f9c"']}, ["CheckoutHigh5xx"]),
        ({"rule_type": "recording"}, None),
        ({"rule_limit": 1}, ["CheckoutHigh5xx"]),
    ],
)
def test_list_filters(args, titles):
    rows = _list(**args)
    # Go marshals an empty (nil) summary slice as null.
    assert (None if rows is None else [r["title"] for r in rows]) == titles


def test_list_rejects_invalid_filters():
    with pytest.raises(ToolError, match="invalid state"):
        _list(states=["broken"])
    with pytest.raises(ToolError, match="mutually exclusive"):
        _list(folder_uid="a", search_folder="b")
    with pytest.raises(ToolError, match="invalid label selector"):
        _list(label_selectors=['{team=="shop"}'])


def test_list_maps_no_alert_then_get_maps_the_alert(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    def alerts():
        return runtime.graph.db.execute(
            "MATCH (a:Alert) RETURN a.key AS key, properties(a) AS props"
        ).fetchall()

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("grafana_alerting_rules_read", {"operation": "list"})
            after_list = alerts()
            await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "checkout-high-5xx"},
            )
            return after_list, alerts()

    try:
        after_list, after_get = asyncio.run(scenario())
    finally:
        runtime.close()
    assert after_list == []
    [alert] = after_get
    assert alert["key"] == "CheckoutHigh5xx/shop/checkout-7f9c"
    props = alert["props"]
    assert (props["namespace"], props["pod"]) == ("shop", "checkout-7f9c")
    assert props["time"] == "2026-11-15T10:05:00Z"
    assert props["time_meaning"] == "active_since"
