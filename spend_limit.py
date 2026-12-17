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
5. With a shared total, writes this account's spend per principal to one DynamoDB
   table that several accounts share, with a heartbeat row. A writer sends nothing.
   The notifier also reads the table, warns on each principal's spend summed across
   the accounts, and names any account whose heartbeat is more than 15 minutes old.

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
HEARTBEAT = "#heartbeat#"
# Three missed 5-minute runs.
STALE_AFTER = dt.timedelta(minutes=15)
# DynamoDB deletes a week's rows this long after the week ends.
SHARED_TTL = dt.timedelta(days=35)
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


def notice(
    notes, pacing, period, spend, exclude=(), include=None, unattributed=None, limits=None, elapsed=None,
    breakdown=None, header=(),
):
    """The text of a notice: the notes, the pacing, and each principal's spend.

    notes are (principal key, text) pairs. Notes and spend of the principals in exclude
    are left out. When include is not None, only the principals in it stay in; a note
    with no principal key stays in either way. Returns None when no note is left.
    unattributed is Mantle spend per project that has no owner. It is not a principal,
    so no filter removes it, and it never makes a notice by itself. A project whose
    spend rounds to $0.0000 is left out, and the section with it when none is left.
    With limits (USD per principal key) and elapsed (elapsed_fraction), the spend is a
    table: spent, share of the limit, and where the rate so far ends the period.
    breakdown ({principal key: {account: USD}}, from a shared total) adds a line under
    each principal with its spend per account. header lines go first, ahead of the
    notes; they never make a notice by themselves.
    """
    def shown(key):
        return key not in exclude and (include is None or key in include)

    texts = [text for key, text in notes if key is None or shown(key)]
    if not texts:
        return None
    ranked = [(k, v) for k, v in sorted(spend.items(), key=lambda kv: -kv[1]) if shown(k)]
    orphans = [(k, v) for k, v in sorted((unattributed or {}).items(), key=lambda kv: -kv[1]) if v >= 0.00005]
    if limits is not None and elapsed is not None:
        lines = [f"Spend this {period}, {elapsed:.0%} of the {period} gone (USD):"]
        if ranked:
            table = spend_table(
                [("principal", "spent", "of limit", "on pace for")]
                + [
                    (
                        k,
                        usd(v),
                        f"{v / limits[k]:.0%} of {usd(limits[k])}" if limits.get(k) else "",
                        usd(projected(v, elapsed)) if projected(v, elapsed) is not None else "",
                    )
                    for k, v in ranked
                ]
            )
            lines.append(table[0])
            for (k, _), row in zip(ranked, table[1:]):
                lines += [row] + by_account(k, breakdown)
    else:
        lines = [f"Spend this {period} (USD):"]
        for k, v in ranked:
            lines += [f"  {k}: {usd(v)}"] + by_account(k, breakdown)
    return "\n".join(
        list(header)
        + texts
        + ([pacing] if pacing else [])
        + [""]
        + lines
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


def elapsed_fraction(period, now, holidays=frozenset()):
    """How much of now's period has passed, from 0 to 1, counted the way the limit paces.

    A day counts by the clock. A week or a month counts business days, as paced_limit
    does: each business day before today counts whole, today counts by the clock if it
    is a business day, and weekends and holidays count nothing. A period with no
    business day in it counts by the clock.
    """
    start, end = period_bounds(period, now)
    clock = (now - start) / (end - start)
    if period == "day":
        return clock
    total = passed = 0.0
    for n in range((end - start).days):
        day = start + dt.timedelta(days=n)
        if day.weekday() >= 5 or day.date() in holidays:
            continue
        total += 1
        if day + dt.timedelta(days=1) <= now:
            passed += 1
        elif day <= now:
            passed += (now - day) / dt.timedelta(days=1)
    return passed / total if total else clock


def projected(spent, elapsed):
    """Spend at the end of the period if it goes on at the rate so far. None before any
    of the period has passed, when there is no rate yet."""
    return spent / elapsed if elapsed > 0 else None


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


def flatten(name):
    """A model name with every separator written the same way, to compare two names.

    Vendors separate a version differently, so a price key and the model ID it belongs
    to can disagree on one character. Anthropic's ID is claude-3-5-sonnet and OpenAI's
    is gpt-5.6-terra, from a price list that says "Claude 3.5 Sonnet" and "GPT-5.6
    Terra". A key is looked for inside the model ID, so a key that keeps the dot is
    never found in an ID that uses a dash. The model then takes the default price, and
    nothing says that it did.
    """
    return re.sub(r"[ ._-]+", "-", name.strip().lower())


def price(row, prices):
    """USD for one row of the query: tokens of one principal for one model."""
    model = flatten(row.get("modelId", ""))
    rate = prices["default"]
    for key in sorted(prices, key=lambda name: len(flatten(name)), reverse=True):
        if key != "default" and flatten(key) in model:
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


def warning(principal, spent, limit, elapsed=None, period=None):
    """One principal's warning line. With elapsed, the line leads with the pace: the share
    of the limit spent against the share of the period gone, and where the rate so far
    ends the period."""
    if elapsed is not None and elapsed > 0:
        pace = "over pace" if spent / limit > elapsed else "under pace"
        end = projected(spent, elapsed)
        return (
            f"{principal['key']} is {pace}: {spent / limit:.0%} spent, {elapsed:.0%} of the {period} gone."
            f" At this rate: about {usd(end)} of {usd(limit)} by the end of the {period}."
        )
    # A person has "their" limit, a workload role or IAM user "its".
    owner = "their" if principal["kind"] == "human" else "its"
    return f"warning: {principal['key']} spent {usd(spent)}, {spent / limit:.0%} of {owner} {usd(limit)} limit"


def spend_table(rows):
    """Rows of strings as a plain-text table: the first column left-aligned, the rest
    right-aligned, two spaces apart. Email clients show it in any font as long as the
    columns line up in a fixed-width one; SNS email is fixed-width."""
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return [
        "  " + "  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(r, widths))).rstrip()
        for r in rows
    ]


def by_account(key, breakdown):
    """The line under a principal's spend that splits it by account, largest first.
    Empty without a breakdown for that principal."""
    accounts = (breakdown or {}).get(key)
    if not accounts:
        return []
    parts = [f"{w} {usd(v)}" for w, v in sorted(accounts.items(), key=lambda wv: (-wv[1], wv[0]))]
    return ["      by account: " + ", ".join(parts)]


def shared_items(spend, writer, period_start, period_end, now):
    """The DynamoDB items one run writes to the shared table, in low-level client form:
    one row per principal with its spend this period, then the heartbeat row.

    Every account owns its own rows and overwrites them each run, so a retried or missed
    run never counts twice.
    """
    period = {"S": period_start.isoformat()}
    stamp = {"S": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    ttl = {"N": str(int((period_end + SHARED_TTL).timestamp()))}
    rows = [
        {
            "period": period,
            "entry": {"S": f"{key}#{writer}"},
            "spend_usd": {"N": f"{spent:.6f}"},
            "updated_at": stamp,
            "ttl": ttl,
        }
        for key, spent in sorted(spend.items())
    ]
    return rows + [{"period": period, "entry": {"S": HEARTBEAT + writer}, "updated_at": stamp, "ttl": ttl}]


def parse_shared(items):
    """Items read back from the shared table, as ({writer: {principal key: USD}},
    {writer: last heartbeat})."""
    per_writer, beats = {}, {}
    for item in items:
        entry = item["entry"]["S"]
        if entry.startswith(HEARTBEAT):
            beats[entry[len(HEARTBEAT):]] = parse(item["updated_at"]["S"])
            continue
        key, _, writer = entry.rpartition("#")
        if key and writer and "spend_usd" in item:
            per_writer.setdefault(writer, {})[key] = float(item["spend_usd"]["N"])
    return per_writer, beats


def combine_shared(per_writer, self_writer, own_spend):
    """Each principal's spend summed across accounts, and the split by account.

    This account's spend comes from this run, not the table, so a read that lags the
    write cannot drop it. Rows of zero from other accounts add nothing and are left out.
    """
    writers = {w: {k: v for k, v in rows.items() if v > 0} for w, rows in per_writer.items() if w != self_writer}
    writers[self_writer] = dict(own_spend)
    totals, breakdown = {}, {}
    for writer, rows in writers.items():
        for key, spent in rows.items():
            totals[key] = totals.get(key, 0.0) + spent
            breakdown.setdefault(key, {})[writer] = spent
    return totals, breakdown


def stale_writers(beats, now, self_writer, max_age=STALE_AFTER):
    """(writer, last heartbeat) of each other account whose counter has not run within
    max_age. A developer who stops calling models keeps a fresh heartbeat; only a failed
    run, a revoked key or an unreachable table makes one stale."""
    return [(w, t) for w, t in sorted(beats.items()) if w != self_writer and now - t > max_age]


def stale_line(writer, at):
    return (
        f"shared total: the counter in {writer} stopped. Its spend is as of"
        f" {at:%Y-%m-%d %H:%M} UTC, its last heartbeat."
    )


def unavailable_line(writer, error):
    return (
        f"shared total unavailable ({error}): this notice counts only the spend in {writer},"
        " not the other accounts'."
    )


def deliveries(message, body, topic_arn, email, notify):
    """Where a notice goes: ("sns", text) and ("ses", text). A writer of a shared total
    (notify false) sends nothing, whatever it has to say."""
    if not notify:
        return []
    out = []
    if message and topic_arn:
        out.append(("sns", message))
    if email and body:
        out.append(("ses", body))
    return out


def previous_period_start(period, period_start):
    return period_bounds(period, period_start - dt.timedelta(seconds=1))[0]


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
    holidays = {dt.date.fromisoformat(d) for d in json.loads(cfg.get("HolidaysJson") or "[]")}
    elapsed = elapsed_fraction(period, now, holidays)
    # With WarnOnPace, a threshold warning goes out only when the rate so far ends the
    # period over the limit. Half the limit spent with most of the week gone is on track.
    warn_on_pace = str(cfg.get("WarnOnPace", "false")).lower() == "true"
    if cfg.get("MonthlyBudgetUsd"):
        budget = float(cfg["MonthlyBudgetUsd"])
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

    # The shared total. Every instance writes its own rows; only the notifier reads the
    # table and warns on the combined spend. A failure here never fails the run: the
    # notifier's heartbeat check is what reports a writer that cannot write.
    shared = json.loads(cfg.get("SharedTotalJson") or "null")
    notify = shared is None or bool(shared.get("notify"))
    header, breakdown, shared_out = [], None, None
    if shared:
        writer = shared["writer_name"]
        shared_out = {"writer": writer}
        # A principal counted from the end of a block may have no spend since; its row
        # still has to drop to zero.
        own = {k: spend.get(k, 0.0) for k in set(spend) | {k for k, v in pstate.items() if v.get("since")}}
        table = None
        try:
            table = _shared_client(shared)
            if not dry_run:
                for item in shared_items(own, writer, period_start, period_end, now):
                    table.put_item(TableName=_table_name(shared["table_arn"]), Item=item)
                shared_out["written"] = len(own) + 1
        except Exception as exc:  # noqa: BLE001 - reported, and seen by the notifier as a stale heartbeat
            shared_out["writeError"] = str(exc)
        if notify:
            try:
                if table is None:
                    raise RuntimeError(shared_out.get("writeError", "no table client"))
                name = _table_name(shared["table_arn"])
                per_writer, beats = parse_shared(_shared_query(table, name, period_start.isoformat()))
                _, earlier = parse_shared(
                    _shared_query(table, name, previous_period_start(period, period_start).isoformat(), HEARTBEAT)
                )
                # A writer that stopped before this period began has no row in it yet.
                beats = {**earlier, **beats}
                spend, breakdown = combine_shared(per_writer, writer, spend)
                for key in spend:
                    if key not in who:
                        who[key] = principal_from_key(key, cfg["Partition"], cfg["AccountId"])
                # Each stopped counter makes one notice per period; after that it rides
                # along at the top of any other notice.
                announced = set(state.get("stale") or [])
                stale = stale_writers(beats, now, writer)
                for w, at in stale:
                    if w in announced:
                        header.append(stale_line(w, at))
                    else:
                        notes.append((None, stale_line(w, at)))
                state["stale"] = [w for w, _ in stale]
                shared_out.update({"writers": sorted(set(per_writer) | {writer}), "stale": state["stale"]})
            except Exception as exc:  # noqa: BLE001 - the notice falls back to this account's spend
                header.insert(0, unavailable_line(writer, exc))
                shared_out["readError"] = str(exc)

    # Warnings and, in block mode, new blocks. In warn mode a principal at its limit
    # gets one notice per period and nothing else.
    limit_of = {}
    for key, spent in sorted(spend.items()):
        p = who[key]
        limit = limit_for(p, limits, overrides, defaults, now)
        limit_of[key] = limit
        entry = pstate.setdefault(key, {"warned": [], "sid": None})
        on_track = warn_on_pace and (projected(spent, elapsed) or 0) < limit
        for frac in warn_at:
            if spent >= frac * limit and frac not in entry["warned"] and spent < limit and not on_track:
                entry["warned"].append(frac)
                notes.append((key, warning(p, spent, limit, elapsed, period)))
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
        message = notice(out_notes, pacing, cfg["Period"], spend, *shown, unattributed, limit_of, elapsed, breakdown, header)
        body = email and message
        for channel, text in deliveries(message, body, cfg.get("TopicArn"), email, notify):
            if channel == "sns":
                boto3.client("sns").publish(TopicArn=cfg["TopicArn"], Subject=subject, Message=text)
            else:
                _send_email(email, subject, text)

    return {
        "dryRun": dry_run,
        "policyChanged": policy_changed,
        "humanLimitUsd": round(human, 4),
        "notes": [text for _, text in notes],
        "spend": {k: round(v, 4) for k, v in spend.items()},
        "mantleUnattributed": {k: round(v, 4) for k, v in unattributed.items()},
        "sharedTotal": shared_out,
    }


def _table_name(table_arn):
    return table_arn.split(":table/", 1)[1]


def _shared_client(shared):
    """A DynamoDB client for the shared table, in the table's Region.

    In another partition no role can be assumed, so the client signs with the access
    key in shared["secret_arn"]: JSON {"access_key_id": ..., "secret_access_key": ...}.
    """
    region = shared["table_arn"].split(":")[3]
    if not shared.get("secret_arn"):
        return boto3.client("dynamodb", region_name=region)
    secret = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=shared["secret_arn"])["SecretString"])
    session = boto3.session.Session(
        aws_access_key_id=secret["access_key_id"],
        aws_secret_access_key=secret["secret_access_key"],
        region_name=region,
    )
    return session.client("dynamodb")


def _shared_query(table, name, period, prefix=None):
    """Every item of one period, or only the entries that start with prefix."""
    condition = "#p = :p" + (" AND begins_with(#e, :e)" if prefix else "")
    names = {"#p": "period", **({"#e": "entry"} if prefix else {})}
    values = {":p": {"S": period}, **({":e": {"S": prefix}} if prefix else {})}
    items, start = [], None
    while True:
        page = table.query(
            TableName=name,
            KeyConditionExpression=condition,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            **({"ExclusiveStartKey": start} if start else {}),
        )
        items += page.get("Items", [])
        start = page.get("LastEvaluatedKey")
        if not start:
            return items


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
