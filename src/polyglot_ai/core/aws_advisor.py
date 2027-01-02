"""On-demand AWS reports. Accept verified CLI reads and return display fields only."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from polyglot_ai.core import aws_cli

# One page per source. In particular, a refresh must never silently run a
# series of paid queries. Keep inline JSON short enough for Windows argv.
METRIC_LIMIT = 50
METRICS = {
    "lambda": ("Lambda", "FunctionName", "Invocations", "Sum", "Invocations"),
    "ec2": ("EC2", "InstanceId", "NetworkIn", "Sum", "Bytes received"),
    "rds": ("RDS", "DBInstanceIdentifier", "DatabaseConnections", "Maximum", "Peak connections"),
    "sqs": ("SQS", "QueueName", "NumberOfMessagesSent", "Sum", "Messages sent"),
    "sns": ("SNS", "TopicName", "NumberOfMessagesPublished", "Sum", "Messages published"),
    "elb": ("ApplicationELB", "LoadBalancer", "RequestCount", "Sum", "Requests"),
}


@dataclass(frozen=True)
class Section:
    summary: str
    rows: tuple[tuple[str, ...], ...] = ()


def _number(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or abs(number.adjusted()) > 30:
        raise ValueError("Invalid amount")
    return number


def _costs(data):
    totals = defaultdict(Decimal)
    estimated = False
    for period in data["ResultsByTime"]:
        estimated |= bool(period.get("Estimated"))
        for group in period["Groups"]:
            money = group["Metrics"]["UnblendedCost"]
            totals[group["Keys"][0], money["Unit"]] += _number(money["Amount"])
    if not totals:
        return Section(
            "No billing data returned for this period. Check Cost Explorer access and data availability."
        )
    by_unit = defaultdict(Decimal)
    rows = []
    for (service, unit), amount in sorted(totals.items(), key=lambda pair: -pair[1]):
        by_unit[unit] += amount
        rows.append((service, f"{amount:,.4f}", unit))
    amounts = " · ".join(f"{amount:,.2f} {unit}" for unit, amount in by_unit.items())
    prefix = "Partial results · subtotal" if data.get("NextPageToken") else "Unblended cost"
    return Section(f"{prefix} · {amounts}" + (" · estimated" if estimated else ""), tuple(rows))


def _idle(data, account, region):
    partial = bool(data.get("nextToken") or data.get("errors"))
    rows = []
    for item in data["idleRecommendations"]:
        arn = item.get("resourceArn", "").split(":", 5)
        if (
            item.get("accountId") != account
            or len(arn) != 6
            or arn[3:5] != [region, account]
            or item.get("finding") not in {"Unused", "Unattached", "Idle"}
        ):
            partial = True
            continue
        savings = (item.get("savingsOpportunity") or {}).get("estimatedMonthlySavings") or {}
        estimate = "—"
        if savings.get("value") is not None and savings.get("currency"):
            estimate = f"{_number(savings['value']):,.2f} {savings['currency']}"
        days = item.get("lookBackPeriodInDays")
        rows.append(
            (
                item.get("resourceId") or arn[-1],
                item.get("resourceType", "—"),
                item["finding"],
                estimate,
                f"{days:g} days" if days else "—",
                str(item.get("lastRefreshTimestamp") or "—")[:10],
            )
        )
    summary = f"{len(rows)} {'recommendation' if len(rows) == 1 else 'recommendations'} · Review each finding against recent activity."
    if not rows:
        summary = "No idle recommendations returned. Some resources may lack coverage."
    if partial:
        summary = "Partial results · " + summary
    return Section(summary, tuple(rows))


def _metric_targets(overview):
    # Round-robin across services so a large Lambda inventory cannot crowd
    # out every database and instance.
    by_type = []
    for key, (namespace, dimension, metric, stat, label) in METRICS.items():
        targets = []
        for row in overview.get(key, []):
            value = row.get("id") if key == "ec2" else row.get("name")
            if key == "elb":
                value = row.get("arn", "").partition(":loadbalancer/")[2]
                if not value.startswith("app/"):
                    continue
            if not value:
                continue
            spec = {
                "Namespace": "AWS/" + namespace,
                "MetricName": metric,
                "Dimensions": [{"Name": dimension, "Value": value}],
            }
            targets.append(
                (
                    row.get("label") or value,
                    namespace,
                    label,
                    {"Metric": spec, "Period": 86400, "Stat": stat},
                )
            )
        by_type.append(targets)
    return [group[i] for i in range(max(map(len, by_type))) for group in by_type if i < len(group)]


def _activity(data, targets):
    samples = {m["Id"]: m for m in data["MetricDataResults"]}
    rows = []
    partial = bool(data.get("NextToken") or data.get("Messages") or len(targets) > METRIC_LIMIT)
    for i, (name, service, label, query) in enumerate(targets[:METRIC_LIMIT]):
        sample = samples.get(f"m{i}", {})
        values = sample.get("Values", [])
        state = "No data"
        amount = "—"
        if sample.get("StatusCode") != "Complete":
            partial = True
            state = "Unavailable"
        elif values:
            readings = list(map(_number, values))
            total = max(readings) if query["Stat"] == "Maximum" else sum(readings)
            amount = f"{total:,f}"
            state = "Activity observed" if total > 0 else "No activity recorded"
        rows.append((name, service, state, label, amount))
    counts = Counter(row[2] for row in rows)
    measured = counts["Activity observed"] + counts["No activity recorded"]
    summary = (
        f"{measured} with readings · {counts['Activity observed']} with activity · "
        f"{counts['No activity recorded']} with zero activity · "
        f"{counts['No data']} without data · {counts['Unavailable']} unavailable. "
        "Zero or missing samples do not establish idleness."
    )
    if partial:
        summary = f"Partial results · {len(rows)} of {len(targets)} queried. " + summary
    return Section(summary, tuple(rows))


def report(run, context, overview, end: date, selected):
    """One explicit, account-scoped request per selected source, with independent errors."""
    result = {}
    account, region = context.account, context.region

    def read(key, args, permission, parse, endpoint=region):
        output, code = run(
            [*args, "--no-paginate"], profile=context.profile, region=endpoint, timeout=30
        )
        if code:
            result[key] = Section(
                f"Unavailable · Check {permission} and service access. {aws_cli.explain_error(output)}"
            )
            return
        try:
            result[key] = parse(json.loads(output))
        except (InvalidOperation, KeyError, TypeError, ValueError, AttributeError, IndexError):
            result[key] = Section("Unavailable · AWS returned incomplete or invalid data.")

    if "costs" in selected:
        if context.arn.startswith("arn:aws:"):
            read(
                "costs",
                [
                    "ce",
                    "get-cost-and-usage",
                    "--time-period",
                    f"Start={end - timedelta(days=30)},End={end}",
                    "--granularity",
                    "MONTHLY",
                    "--metrics",
                    "UnblendedCost",
                    "--group-by",
                    "Type=DIMENSION,Key=SERVICE",
                    "--filter",
                    json.dumps({"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account]}}),
                ],
                "ce:GetCostAndUsage",
                _costs,
                "us-east-1",
            )
        else:
            result["costs"] = Section(
                "Cost Explorer in this view supports the commercial AWS partition only."
            )
    if "idle" in selected:
        read(
            "idle",
            [
                "compute-optimizer",
                "get-idle-recommendations",
                "--account-ids",
                account,
                "--max-results",
                "100",
            ],
            "compute-optimizer:GetIdleRecommendations, Compute Optimizer enrollment",
            lambda data: _idle(data, account, region),
        )
    if "activity" in selected:
        targets = _metric_targets(overview)
        if targets:
            queries = [
                {"Id": f"m{i}", "MetricStat": target[-1]}
                for i, target in enumerate(targets[:METRIC_LIMIT])
            ]
            read(
                "activity",
                [
                    "cloudwatch",
                    "get-metric-data",
                    "--start-time",
                    f"{end - timedelta(days=14)}T00:00:00Z",
                    "--end-time",
                    f"{end}T00:00:00Z",
                    "--metric-data-queries",
                    json.dumps(queries, separators=(",", ":")),
                ],
                "cloudwatch:GetMetricData",
                lambda data: _activity(data, targets),
            )
        else:
            result["activity"] = Section(
                "No supported resources in the loaded inventory. Check the region and service permissions."
            )
    return result
