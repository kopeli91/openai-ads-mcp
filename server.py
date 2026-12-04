#!/usr/bin/env python3
"""openai-ads-mcp — read-only OpenAI Ads (ChatGPT ads) MCP, stdio transport.

Built against the Advertiser API reference at
https://developers.openai.com/ads/llms-full.txt. One file, key kept outside the
repo (default ~/.openai-ads/openai_ads.env, override with OPENAI_ADS_SECRETS_DIR),
no write endpoints exposed.

Auth: `Authorization: Bearer <key>`. The key is created in Ads Manager > Settings
and is scoped to ONE ad account, so there is no account id to pass. It is NOT an
OpenAI Platform API key, even though both start with sk-.

Read-only guard: Ads Manager keys have no read-only option, so this server is the
guard. Every call goes through `_get`, except `conversions`, which uses
POST /conversions/insights. The docs describe that endpoint only as a way to
retrieve conversion counts, so it is treated as a query; nothing else POSTs.
The API key has full access (Ads Manager has no read-only keys), so this code is the
only guard: never add a generic POST/PATCH/DELETE helper or a tool that takes a path.

Verified against a live account:
  - spend is in account-currency decimals, NOT micros (clicks x cpc = spend).
  - prefixed metric names in fields[] (campaign.spend) work; rows come back flat.
"""
import json
import os
import re
import time
from datetime import date, timedelta

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

SEC = os.path.expanduser(os.environ.get("OPENAI_ADS_SECRETS_DIR", "~/.openai-ads"))
ENV_FILE = f"{SEC}/openai_ads.env"
BASE = "https://api.ads.openai.com/v1"
MAX_PAGES = 20  # hard stop on cursor loops

DEFAULT_METRICS = ["impressions", "clicks", "spend", "ctr", "cpc", "cpm", "conversions"]
NAME_FIELD = {"campaign": "campaign.name", "ad_group": "ad_group.name", "ad": "ad.name"}


def _key() -> str:
    # Loaded lazily so the server still starts (and says why) before the key exists.
    load_dotenv(ENV_FILE)
    key = os.environ.get("OPENAI_ADS_API_KEY")
    if not key:
        raise RuntimeError(
            f"No OPENAI_ADS_API_KEY in {ENV_FILE}. Create a key in Ads Manager > Settings "
            "(read-only if offered) and save it there as OPENAI_ADS_API_KEY=..."
        )
    return key


def _get(path: str, params=None) -> dict:
    try:
        r = requests.get(
            f"{BASE}{path}",
            headers={"Authorization": f"Bearer {_key()}"},
            params=params,
            timeout=60,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"GET {path} failed: {type(e).__name__}") from None
    if not r.ok:
        raise RuntimeError(f"GET {path} -> {r.status_code}: {r.text[:500]}")
    return r.json()


def _list_all(path: str, params: list) -> list:
    """Follow the documented cursor envelope: data / has_more / last_id -> after."""
    out, after = [], None
    for _ in range(MAX_PAGES):
        p = list(params) + ([("after", after)] if after else [])
        res = _get(path, p)
        out.extend(res.get("data", []))
        if not res.get("has_more"):
            break
        after = res.get("last_id")
    return out


SCOPES = {"ad_account", "campaign", "ad_group", "ad"}
RE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


def _id(value: str, what: str) -> str:
    """IDs only ever contain letters, digits, - and _; anything else could inject into a URL."""
    value = str(value).strip()
    if not RE_ID.fullmatch(value):
        raise RuntimeError(f"Invalid {what}: {value[:60]!r}")
    return value


def _date_range(since: str, until: str) -> str:
    # GET insights: `until` is inclusive (normalised to next local midnight).
    return json.dumps({"type": "date_range", "since": since, "until": until})


def _default_dates(since: str, until: str) -> tuple:
    if not until:
        until = (date.today() - timedelta(days=1)).isoformat()
    if not since:
        since = (date.fromisoformat(until) - timedelta(days=6)).isoformat()
    return since, until


mcp = FastMCP("openai-ads")


@mcp.tool()
def account() -> dict:
    """The ad account the key belongs to: name, status, timezone, currency_code, review state."""
    return _get("/ad_account")


@mcp.tool()
def campaigns(status: str = "all", serving_issues: bool = False) -> list:
    """All campaigns (id, name, status, budget, dates, bidding). status filters client-side,
    e.g. 'active' or 'paused'; 'all' returns everything. serving_issues adds why a campaign
    isn't delivering."""
    params = [("limit", 500)]
    if serving_issues:
        params.append(("include[]", "serving_issues"))
    rows = _list_all("/campaigns", params)
    if status != "all":
        rows = [c for c in rows if str(c.get("status", "")).lower() == status.lower()]
    return rows


@mcp.tool()
def ad_groups(campaign_id: str, serving_issues: bool = False) -> list:
    """Ad groups in one campaign. serving_issues also adds bid_too_low and serving issues."""
    params = [("campaign_id", _id(campaign_id, "campaign_id")), ("limit", 500)]
    if serving_issues:
        params += [("include[]", "serving_issues"), ("include[]", "bid_too_low")]
    return _list_all("/ad_groups", params)


@mcp.tool()
def ads(ad_group_id: str, serving_issues: bool = False) -> list:
    """Ads in one ad group, with the nested creative (title, body, image_url, target_url)."""
    params = [("ad_group_id", _id(ad_group_id, "ad_group_id")), ("limit", 500)]
    if serving_issues:
        params.append(("include[]", "serving_issues"))
    return _list_all("/ads", params)


@mcp.tool()
def insights(
    aggregation_level: str = "campaign",
    since: str = "",
    until: str = "",
    time_granularity: str = "none",
    scope: str = "ad_account",
    scope_id: str = "",
    metrics: list[str] | None = None,
    segment: str = "",
    campaign_ids: list[str] | None = None,
    attribution_window_days: int = 30,
    view_through_days: int = 1,
    limit: int = 2000,
) -> dict:
    """Delivery + conversion metrics.

    aggregation_level: ad_account | campaign | ad_group | ad (row entity).
    since/until: YYYY-MM-DD, until inclusive, account timezone. Default = last 7 full days.
    time_granularity: none | daily | monthly | hourly.
    scope: ad_account (default) | campaign | ad_group | ad, with scope_id for the non-account ones.
    metrics: bare names (impressions, clicks, spend, ctr, cpc, cpm, conversions, post_click_cvr);
      prefixed with the aggregation level automatically.
    segment: '' | country | device | platform | product (one at most; platform = delivery only).
    campaign_ids: optional filter.
    attribution_window_days: 7 | 14 | 30 (click). view_through_days: 0 | 1.
    """
    since, until = _default_dates(since, until)
    lvl = aggregation_level
    params = [
        ("aggregation_level", lvl),
        ("time_granularity", time_granularity),
        ("time_ranges[]", _date_range(since, until)),
        ("limit", min(max(limit, 1), 2000)),
        ("attribution_window_days", attribution_window_days),
        ("view_through_attribution_window_days", view_through_days),
    ]
    for m in metrics or DEFAULT_METRICS:
        params.append(("fields[]", m if "." in m else f"{lvl}.{m}"))
    if lvl in NAME_FIELD:
        params.append(("fields[]", NAME_FIELD[lvl]))
    if segment:
        params.append(("segments[]", segment))
    if campaign_ids:
        params.append(("filters[]", json.dumps(
            {"field": "campaign.id", "operator": "IN", "value": [_id(c, "campaign_id") for c in campaign_ids]})))

    if scope not in SCOPES:
        raise RuntimeError(f"scope must be one of: {', '.join(sorted(SCOPES))}")
    path = "/ad_account/insights" if scope == "ad_account" else f"/{scope}s/{_id(scope_id, 'scope_id')}/insights"
    rows = _list_all(path, params)
    return {"since": since, "until": until, "aggregation_level": lvl, "rows": rows}


@mcp.tool()
def conversions(
    aggregation_level: str = "campaign",
    entity_ids: list[str] | None = None,
    since: str = "",
    until: str = "",
    daily: bool = False,
    breakdown: str = "",
    attribution_window_days: int = 30,
    view_through_days: int = 1,
) -> dict:
    """Goal conversions split click-through vs view-through, plus attributed sales.
    aggregation_level: campaign | ad_group | ad. entity_ids: omit for an account total.
    breakdown: '' | country | device. Max 365 days, full days in account timezone.
    Uses POST /conversions/insights (a documented query endpoint, no write effect)."""
    since, until = _default_dates(since, until)
    # This endpoint documents its range end as exclusive -> add a day to keep `until` inclusive.
    end_excl = (date.fromisoformat(until) + timedelta(days=1)).isoformat()
    body = {
        "aggregation_level": aggregation_level,
        "time_ranges": [json.dumps({"type": "date_range", "since": since, "until": end_excl})],
        "time_granularity": "daily" if daily else "none",
        "group_by_entity": bool(entity_ids),
        "breakdown": breakdown or None,
        "attribution_window_days": attribution_window_days,
        "view_through_attribution_window_days": view_through_days,
    }
    if entity_ids:
        body["entity_ids"] = entity_ids
    try:
        r = requests.post(
            f"{BASE}/conversions/insights",
            headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"},
            json=body,
            timeout=60,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"POST /conversions/insights failed: {type(e).__name__}") from None
    if not r.ok:
        raise RuntimeError(f"POST /conversions/insights -> {r.status_code}: {r.text[:500]}")
    return {"since": since, "until": until, **r.json()}


@mcp.tool()
def change_history(days: int = 14, campaign_id: str = "", limit: int = 100) -> list:
    """Account change log (audit_logs), newest first. Default last 14 days. Optional campaign_id filter."""
    end = int(time.time())
    params = [
        ("start_time", end - days * 86400),
        ("end_time", end),
        ("order", "desc"),
        ("limit", min(max(limit, 1), 100)),
    ]
    if campaign_id:
        params.append(("campaign_id", _id(campaign_id, "campaign_id")))
    return _list_all("/audit_logs", params)


@mcp.tool()
def recommendations(window_days: int = 7) -> dict:
    """OpenAI's own agent insights report for the account. window_days: 1 | 7 | 14 | 30."""
    return _get("/ad_account/agent_insights", [("window_days", window_days)])


if __name__ == "__main__":
    mcp.run()
