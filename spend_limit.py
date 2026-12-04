"""Bedrock spend limit per principal, for one AWS account.

Runs inside SSM Automation (aws:executeScript) on a schedule. Each run:

1. Prices every principal's Bedrock tokens for the current period, per model, from the
   invocation logs in each Region.
2. Drops blocks whose time is up. That principal's spend then counts again from the
   moment the block ended, so the usage that caused the block does not cause another.
3. Sends a warning when a principal passes a warning threshold, once per threshold
   per period: to the SNS topic, and through SES when an email is configured. Both
   channels take the notice's recipient filter from the email config (include and
   exclude), and a run with nothing to say sends nothing to either.
4. Blocks each principal over its limit with a deny statement in one managed policy,
   each deny ending by itself through aws:CurrentTime even if this script stops.
   With enforcement = warn there are no deny statements: any still in the policy are
   removed, and a principal at its limit gets one notice per period instead.

Principals:
  human     a role session whose role name matches a human pattern (by default
            AWSReservedSSO_*). Keyed and blocked by session name, which Identity
            Center sets to the user name.
  workload  any other role. Keyed and blocked by role, because workload session names
            change with every pod or task.
  iam user  keyed and blocked by the user ARN.
"""

import datetime as dt
import hashlib
import json
import re
import time

import boto3

SID_PREFIX = "Block"
PLACEHOLDER = {
    "Sid": "NoBlocks",
    "Effect": "Deny",
    "Action": "bedrock:InvokeModel",
    "Resource": "*",
    "Condition": {"StringEquals": {"aws:userid": "no-principal-has-this-id"}},
}
INFERENCE_ACTIONS = [
    "bedrock:InvokeModel",
    "bedrock:InvokeModelWithResponseStream",
    "bedrock:Converse",
    "bedrock:ConverseStream",
    "bedrock:CallWithBearerToken",
    "bedrock:StartAsyncInvoke",
    "bedrock:CreateModelInvocationJob",
    "bedrock-mantle:CreateInference",
    "bedrock-mantle:CallWithBearerToken",
]
QUERY = """
fields identity.arn as principal, modelId,
       input.inputTokenCount as i, output.outputTokenCount as o,
       input.cacheReadInputTokenCount as cr, input.cacheWriteInputTokenCount as cw
| filter ispresent(principal)
| stats sum(i) as in_tokens, sum(o) as out_tokens,
        sum(cr) as cache_read_tokens, sum(cw) as cache_write_tokens by principal, modelId
"""


# --------------------------------------------------------------------------------------
# Pure functions. Tested in tests/test_spend_limit.py without AWS.
# --------------------------------------------------------------------------------------


def period_bounds(period, now):
    """Start and end of the period that contains now, in UTC."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return day, day + dt.timedelta(days=1)
    if period == "week":
        start = day - dt.timedelta(days=day.weekday())
        return start, start + dt.timedelta(days=7)
    if period == "month":
        start = day.replace(day=1)
        end = (start + dt.timedelta(days=32)).replace(day=1)
        return start, end
    raise ValueError(f"unknown period {period!r}")


def usd(x):
    """Dollars for a note: cents from $1 up, four places below, so small limits stay readable."""
    return f"${x:,.2f}" if abs(x) >= 1 else f"${x:.4f}"


def notice(notes, pacing, period, spend, exclude=(), include=None, unattributed=None):
    """The text of a notice: the notes, the pacing, and each principal's spend.

    notes are (principal key, text) pairs. Notes and spend of the principals in exclude
    are left out. When include is not None, only the principals in it stay in; a note
    with no principal key stays in either way. Returns None when no note is left.
    unattributed is Mantle spend per project that has no owner. It is not a principal,
    so no filter removes it, and it never makes a notice by itself.
    """
    def shown(key):
        return key not in exclude and (include is None or key in include)

    texts = [text for key, text in notes if key is None or shown(key)]
    if not texts:
        return None
    ranked = sorted(spend.items(), key=lambda kv: -kv[1])
    orphans = sorted((unattributed or {}).items(), key=lambda kv: -kv[1])
    return "\n".join(
        texts
        + ([pacing] if pacing else [])
        + ["", f"Spend this {period} (USD):"]
        + [f"  {k}: {usd(v)}" for k, v in ranked if shown(k)]
        + (["", "Mantle spend in projects with no owner (USD):"] if orphans else [])
        + [f"  {k}: {usd(v)}" for k, v in orphans]
    )


def business_days(now, holidays):
    """Monday to Friday days in now's UTC month, less the holidays that fall on them."""
    first = now.date().replace(day=1)
    following = (first + dt.timedelta(days=32)).replace(day=1)
    days = (first + dt.timedelta(days=n) for n in range((following - first).days))
    return sum(1 for d in days if d.weekday() < 5 and d not in holidays)


def paced_limit(monthly_usd, now, holidays, period="day"):
    """A monthly budget as the default human limit for now's period, at one daily rate.

    The rate is the budget over the month's business days. Period \"day\" gives every
    day that rate; weekends and holidays get it too, they are only left out of the
    count, so that a month of working days spends the budget. Period \"week\" gives
    the rate times the business days in now's Monday-to-Sunday week, so a holiday
    week warns lower and the weeks together spend the month. Returns the limit and
    the business-day count it came from, for the notice text.
    """
    rate = monthly_usd / business_days(now, holidays)
    if period == "day":
        return rate, business_days(now, holidays)
    if period == "week":
        start, end = period_bounds("week", now)
        days = sum(
            1
            for n in range((end - start).days)
            if (start + dt.timedelta(days=n)).date() not in holidays
            and (start + dt.timedelta(days=n)).weekday() < 5
        )
        return rate * days, days
    raise ValueError(f"pacing is not defined for period {period!r}")


def principal_of(arn, human_patterns, exempt_patterns):
    """Classify the caller in an invocation log record.

    Returns None for a caller the limit does not cover, else a dict with the key that
    spend is summed under, the kind, and the parts the deny statement needs.
    """
    if any(re.search(p, arn) for p in exempt_patterns):
        return None
    m = re.match(r"^arn:([^:]+):sts::(\d+):assumed-role/([^/]+)/(.+)$", arn)
    if m:
        partition, account, role, session = m.groups()
        if any(re.search(p, role) for p in human_patterns):
            return {"key": f"user:{session}", "kind": "human", "name": session}
        return {
            "key": f"role:{role}",
            "kind": "workload",
            "name": role,
            "arns": [
                f"arn:{partition}:iam::{account}:role/{role}",
                f"arn:{partition}:iam::{account}:role/*/{role}",
            ],
        }
    m = re.match(r"^arn:[^:]+:iam::\d+:user/(?:.*/)?([^/]+)$", arn)
    if m:
        return {"key": f"iam-user:{m.group(1)}", "kind": "workload", "name": m.group(1), "arns": [arn]}
    return None


def principal_from_key(key, partition, account):
    """The principal a key names, as principal_of would return it from a log record.

    Mantle usage has no caller, only a project. mantle_projects names each project's
    owner by key, and the block for that key is the same one a logged call would get.
    """
    kind, _, name = key.partition(":")
    if kind == "user" and name:
        return {"key": key, "kind": "human", "name": name}
    if kind in ("role", "iam-user") and name:
        resource = "role" if kind == "role" else "user"
        return {
            "key": key,
            "kind": "workload",
            "name": name,
            "arns": [
                f"arn:{partition}:iam::{account}:{resource}/{name}",
                f"arn:{partition}:iam::{account}:{resource}/*/{name}",
            ],
        }
    raise ValueError(f"principal key {key!r} is not role:<name>, user:<session> or iam-user:<name>")


def merge_totals(per_region):
    """Mantle token sums from several Regions, added up per (project, model)."""
    merged = {}
    for totals in per_region:
        for series, counts in totals.items():
            entry = merged.setdefault(series, {})
            for metric, value in counts.items():
                entry[metric] = entry.get(metric, 0) + value
    return merged


def mantle_rows(totals, projects):
    """(owner key or None, project, row) for each Mantle (project, model), in query-row shape.

    CloudWatch counts Mantle tokens as InputTokens and OutputTokens only, so cached input
    is priced at the input rate.
    """
    return [
        (
            projects.get(project),
            project,
            {"modelId": model, "in_tokens": counts.get("InputTokens", 0), "out_tokens": counts.get("OutputTokens", 0)},
        )
        for (project, model), counts in totals.items()
    ]


def price(row, prices):
    """USD for one row of the query: tokens of one principal for one model."""
    model = row.get("modelId", "")
    rate = prices["default"]
    for key in sorted(prices, key=len, reverse=True):
        if key != "default" and key in model:
            rate = prices[key]
            break
    usd = 0.0
    for field, kind in (
        ("in_tokens", "input"),
        ("out_tokens", "output"),
        ("cache_read_tokens", "cache_read"),
        ("cache_write_tokens", "cache_write"),
    ):
        tokens = float(row.get(field) or 0)
        usd += tokens * rate.get(kind, rate["input"]) / 1_000_000
    return usd


def limit_for(principal, limits, overrides, defaults, now):
    """The limit in USD: an unexpired override, else a per-principal limit, else the default."""
    o = overrides.get(principal["key"])
    if o and parse(o["until"]) > now:
        return float(o["limit_usd"])
    if principal["key"] in limits:
        return float(limits[principal["key"]])
    return float(defaults[principal["kind"]])


def warning(principal, spent, limit):
    # A person has "their" limit, a workload role or IAM user "its".
    owner = "their" if principal["kind"] == "human" else "its"
    return f"warning: {principal['key']} spent {usd(spent)}, {spent / limit:.0%} of {owner} {usd(limit)} limit"


def deny_statement(principal, until):
    digest = hashlib.sha1(principal["key"].encode()).hexdigest()[:8]
    sid = SID_PREFIX + re.sub(r"[^A-Za-z0-9]", "", principal["name"].title())[:48] + digest
    condition = {"DateLessThan": {"aws:CurrentTime": until.strftime("%Y-%m-%dT%H:%M:%SZ")}}
    if principal["kind"] == "human":
        condition["StringLike"] = {"aws:userid": "*:" + principal["name"]}
    else:
        condition["ArnLike"] = {"aws:PrincipalArn": principal["arns"]}
    return {"Sid": sid, "Effect": "Deny", "Action": INFERENCE_ACTIONS, "Resource": "*", "Condition": condition}


def block_end(statement):
    return parse(statement["Condition"]["DateLessThan"]["aws:CurrentTime"])


def parse(s):
    if isinstance(s, dt.datetime):
        return s
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# --------------------------------------------------------------------------------------
# The run.
# --------------------------------------------------------------------------------------


def handler(events, context):
    now = dt.datetime.now(dt.timezone.utc)
    cfg = {k: events[k] for k in events}
    dry_run = str(cfg.get("DryRun", "false")).lower() == "true"
    period = cfg["Period"]
    period_start, period_end = period_bounds(period, now)
    warn_only = cfg.get("Enforcement", "block") == "warn"
    block_minutes = int(cfg["BlockMinutes"])
    human = float(cfg["HumanLimitUsd"])
    pacing = ""
    if cfg.get("MonthlyBudgetUsd"):
        budget = float(cfg["MonthlyBudgetUsd"])
        holidays = {dt.date.fromisoformat(d) for d in json.loads(cfg.get("HolidaysJson") or "[]")}
        human, period_days = paced_limit(budget, now, holidays, period)
        if period == "week":
            pacing = (
                f"Human weekly limit: {usd(human)}, {usd(budget)} a month over"
                f" {business_days(now, holidays)} business days, {period_days} in this week"
            )
        else:
            pacing = (
                f"Human daily limit: {usd(human)}, {usd(budget)} a month"
                f" over {period_days} business days"
            )
    workload = float(cfg["WorkloadLimitUsd"]) if cfg.get("WorkloadLimitUsd") else 2 * human
    defaults = {"human": human, "workload": workload}
    limits = json.loads(cfg["LimitsJson"])
    prices = json.loads(cfg["PricesJson"])
    warn_at = sorted(float(x) for x in json.loads(cfg["WarnAtJson"]))
    human_patterns = json.loads(cfg["HumanPatternsJson"])
    exempt_patterns = json.loads(cfg["ExemptPatternsJson"])
    regions = cfg["Regions"].split(",")

    ssm = boto3.client("ssm")
    iam = boto3.client("iam")
    overrides = _read_json_parameter(ssm, cfg["OverrideParameter"])
    state = _read_json_parameter(ssm, cfg["StateParameter"])
    if state.get("period") != period_start.isoformat():
        state = {"period": period_start.isoformat(), "principals": {}}
    pstate = state["principals"]

    statements = _policy_statements(iam, cfg["PolicyArn"])
    blocks = {s["Sid"]: s for s in statements if s.get("Sid", "").startswith(SID_PREFIX)}
    notes = []

    # Blocks that are gone: warn mode drops all of them (the limit no longer blocks);
    # block mode drops the ones whose time is up. That principal's spend then counts
    # again from the moment the block ended, so the usage that caused the block does
    # not cause another.
    for sid, st in list(blocks.items()):
        ended = block_end(st) <= now
        if warn_only or ended:
            del blocks[sid]
            key = next((k for k, v in pstate.items() if v.get("sid") == sid), None)
            if key:
                back = period_start if warn_only else block_end(st)
                pstate[key].update({"since": back.isoformat(), "sid": None, "warned": []})
            why = "the limit no longer blocks" if warn_only else f"block ended {block_end(st):%Y-%m-%d %H:%M} UTC"
            notes.append((key, f"unblocked {key or sid}, {why}"))

    # Spend this period, per principal, from the start of their window.
    rows = []
    for region in regions:
        rows += [(region, r) for r in _query(region, cfg["LogGroup"], period_start, now)]
    since = {k: parse(v["since"]) for k, v in pstate.items() if v.get("since")}
    late = {k: t for k, t in since.items() if t > period_start}

    spend, who = {}, {}
    for _, row in rows:
        p = principal_of(row["principal"], human_patterns, exempt_patterns)
        if not p or p["key"] in late:
            continue
        who[p["key"]] = p
        spend[p["key"]] = spend.get(p["key"], 0.0) + price(row, prices)
    for key, start in late.items():
        for region in regions:
            for row in _query(region, cfg["LogGroup"], start, now):
                p = principal_of(row["principal"], human_patterns, exempt_patterns)
                if p and p["key"] == key:
                    who[key] = p
                    spend[key] = spend.get(key, 0.0) + price(row, prices)

    # Mantle spend, from the AWS/BedrockMantle token metrics per project and model. An
    # owned project counts for its owner. A project with no owner (default included) is
    # reported and never blocked: no one principal is known to have spent it.
    mantle_projects = json.loads(cfg.get("MantleProjectsJson") or "{}")
    mantle_since = {}

    def mantle(start):
        if start not in mantle_since:
            mantle_since[start] = mantle_rows(merge_totals(_mantle_totals(r, start, now) for r in regions), mantle_projects)
        return mantle_since[start]

    unattributed = {}
    for owner, project, row in mantle(period_start):
        if owner is None:
            unattributed[project] = unattributed.get(project, 0.0) + price(row, prices)
        elif owner not in late:
            who[owner] = principal_from_key(owner, cfg["Partition"], cfg["AccountId"])
            spend[owner] = spend.get(owner, 0.0) + price(row, prices)
    for key, start in late.items():
        for owner, _, row in mantle(start):
            if owner == key:
                who[key] = principal_from_key(key, cfg["Partition"], cfg["AccountId"])
                spend[key] = spend.get(key, 0.0) + price(row, prices)

    # Warnings and, in block mode, new blocks. In warn mode a principal at its limit
    # gets one notice per period and nothing else.
    for key, spent in sorted(spend.items()):
        p = who[key]
        limit = limit_for(p, limits, overrides, defaults, now)
        entry = pstate.setdefault(key, {"warned": [], "sid": None})
        for frac in warn_at:
            if spent >= frac * limit and frac not in entry["warned"] and spent < limit:
                entry["warned"].append(frac)
                notes.append((key, warning(p, spent, limit)))
        if spent >= limit and "limit" not in entry["warned"]:
            entry["warned"].append("limit")
            if warn_only:
                owner = "their" if p["kind"] == "human" else "its"
                notes.append((key, f"limit reached: {key} spent {usd(spent)}, {owner} {usd(limit)} limit (this limit warns and does not block)"))
            elif not entry.get("sid"):
                until = now + dt.timedelta(minutes=block_minutes) if block_minutes else period_end
                st = deny_statement(p, until)
                blocks[st["Sid"]] = st
                entry["sid"] = st["Sid"]
                notes.append((key, f"blocked {key} until {until:%Y-%m-%d %H:%M} UTC: spent {usd(spent)}, limit {usd(limit)}"))

    new_statements = list(blocks.values()) or [PLACEHOLDER]
    policy_changed = new_statements != statements
    if not dry_run:
        if policy_changed:
            _write_policy(iam, cfg["PolicyArn"], new_statements)
        _write_json_parameter(ssm, cfg["StateParameter"], state)
        subject = f"Bedrock spend limit ({'warning' if warn_only else 'threshold notice'}): {cfg['Name']}"[:100]
        # The banner rides along only when there is a notice. Inserted unconditionally,
        # a quiet run emails the banner and the spend block to everyone, every time.
        out_notes = list(notes)
        if warn_only and out_notes:
            out_notes.insert(0, (None, "This is a spend warning from the Bedrock spend limit. It warns and does not block access."))
        email = json.loads(cfg.get("EmailJson") or "null")
        # The SNS topic gets the same filter as the email: who a notice is for is set
        # per deployment in the email config (include, exclude).
        shown = (
            set(email.get("exclude") or []) if email else set(),
            None if not (email and email.get("include")) else set(email["include"]),
        )
        message = notice(out_notes, pacing, cfg["Period"], spend, *shown, unattributed)
        if message and cfg.get("TopicArn"):
            boto3.client("sns").publish(TopicArn=cfg["TopicArn"], Subject=subject, Message=message)
        body = email and notice(out_notes, pacing, cfg["Period"], spend, *shown, unattributed)
        if body:
            _send_email(email, subject, body)

    return {
        "dryRun": dry_run,
        "policyChanged": policy_changed,
        "humanLimitUsd": round(human, 4),
        "notes": [text for _, text in notes],
        "spend": {k: round(v, 4) for k, v in spend.items()},
        "mantleUnattributed": {k: round(v, 4) for k, v in unattributed.items()},
    }


def _mantle_totals(region, start, end):
    """{(project, model): {"InputTokens": n, "OutputTokens": n}} summed from start to end.

    ListMetrics returns a series only if it had data in the last two weeks, so in a
    monthly period, tokens of a project and model that went quiet more than two weeks
    ago are not counted.
    """
    cloudwatch = boto3.client("cloudwatch", region_name=region)
    series = []
    for page in cloudwatch.get_paginator("list_metrics").paginate(Namespace="AWS/BedrockMantle"):
        for metric in page["Metrics"]:
            dims = {d["Name"]: d["Value"] for d in metric["Dimensions"]}
            if metric["MetricName"] in ("InputTokens", "OutputTokens") and set(dims) == {"Project", "Model"}:
                series.append((metric, dims))
    # One period over the whole window, a multiple of an hour so that data of any age
    # within the 63-day hourly retention is accepted.
    span = max(60, int((end - start).total_seconds()))
    period = -(-span // 3600) * 3600
    totals = {}
    for first in range(0, len(series), 500):
        batch = series[first:first + 500]
        queries = [
            {"Id": f"m{n}", "MetricStat": {"Metric": metric, "Period": period, "Stat": "Sum"}}
            for n, (metric, _) in enumerate(batch)
        ]
        for page in cloudwatch.get_paginator("get_metric_data").paginate(
            MetricDataQueries=queries, StartTime=start, EndTime=end
        ):
            for result in page["MetricDataResults"]:
                metric, dims = batch[int(result["Id"][1:])]
                entry = totals.setdefault((dims["Project"], dims["Model"]), {})
                entry[metric["MetricName"]] = entry.get(metric["MetricName"], 0) + sum(result["Values"])
    return totals


def _query(region, log_group, start, end):
    logs = boto3.client("logs", region_name=region)
    qid = logs.start_query(
        logGroupName=log_group,
        startTime=int(start.timestamp()),
        endTime=int(end.timestamp()) + 1,
        queryString=QUERY,
        limit=10000,
    )["queryId"]
    while True:
        res = logs.get_query_results(queryId=qid)
        if res["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        time.sleep(2)
    if res["status"] != "Complete":
        raise RuntimeError(f"Logs Insights query in {region} ended {res['status']}")
    return [{f["field"]: f["value"] for f in r} for r in res["results"]]


def _send_email(email, subject, body):
    # Another account's identity, through its sending authorization policy.
    identity = {"FromEmailAddressIdentityArn": email["identity_arn"]} if email.get("identity_arn") else {}
    boto3.client("sesv2").send_email(
        **identity,
        FromEmailAddress=email["from"],
        Destination={"ToAddresses": email["to"], "BccAddresses": email["bcc"]},
        ReplyToAddresses=email["reply_to"],
        Content={"Simple": {
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
        }},
    )


def _policy_statements(iam, arn):
    version = iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
    doc = iam.get_policy_version(PolicyArn=arn, VersionId=version)["PolicyVersion"]["Document"]
    if isinstance(doc, str):
        doc = json.loads(doc)
    st = doc["Statement"]
    return [s for s in (st if isinstance(st, list) else [st]) if s.get("Sid") != PLACEHOLDER["Sid"]] or [PLACEHOLDER]


def _write_policy(iam, arn, statements):
    # A managed policy keeps at most five versions. Make room by deleting the oldest
    # version that is not the default.
    versions = iam.list_policy_versions(PolicyArn=arn)["Versions"]
    if len(versions) >= 5:
        old = sorted((v for v in versions if not v["IsDefaultVersion"]), key=lambda v: v["CreateDate"])[0]
        iam.delete_policy_version(PolicyArn=arn, VersionId=old["VersionId"])
    iam.create_policy_version(
        PolicyArn=arn,
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": statements}),
        SetAsDefault=True,
    )


def _read_json_parameter(ssm, name):
    return json.loads(ssm.get_parameter(Name=name)["Parameter"]["Value"] or "{}")


def _write_json_parameter(ssm, name, value):
    ssm.put_parameter(Name=name, Value=json.dumps(value), Type="String", Tier="Intelligent-Tiering", Overwrite=True)
