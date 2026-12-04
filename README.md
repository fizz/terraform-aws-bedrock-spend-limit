# terraform-aws-bedrock-spend-limit

A spend limit on Amazon Bedrock for each person and each workload in an AWS account, enforced by IAM, with no Lambda.

Bedrock has token quotas per model and per account, and AWS Budgets reports cost a day late, for the whole account. Neither stops one person or one runaway job from spending the month's budget in an afternoon. This module prices every caller's tokens from the invocation logs every five minutes, emails a warning at 50% and 80% of their limit, and denies them Bedrock at 100% until the period ends.

## Usage

```hcl
module "bedrock_spend_limit" {
  source  = "fizz/bedrock-spend-limit/aws"
  version = "~> 0.1"

  name    = "bedrock-spend-limit"
  regions = ["us-east-1", "us-west-2"]

  period          = "day"
  human_limit_usd = 50 # workloads get twice this unless workload_limit_usd says otherwise

  alert_emails    = ["platform@example.com"]
  attach_to_roles = ["app-api", "batch-worker"]

  # USD per 1M tokens, keyed by text in the model ID. The longest matching key wins.
  prices = {
    "claude-sonnet-5-5" = { input = 2.40, output = 12.00, cache_read = 0.12, cache_write = 3.00 }
    "claude-haiku-5-5"  = { input = 0.12, output = 0.60, cache_read = 0.012, cache_write = 0.15 }
    "default"           = { input = 12.00, output = 60.00 } # the most expensive model you allow
  }
}
```

The limit reads Bedrock's model invocation logs in CloudWatch Logs. If an account has none, add them with the submodule, once per Region:

```hcl
module "bedrock_logging_east" {
  source          = "fizz/bedrock-spend-limit/aws//modules/invocation-logging"
  deliver_content = false # metadata only: caller, model and token counts, which is all the limit reads
}
```

## Prices from the AWS Price List

`scripts/prices.py` writes the `prices` map from the AWS Price List, so the table does not have to be typed by hand:

```sh
uv run scripts/prices.py prices.json us-gov-east-1 us-gov-west-1
```

It reads the standard on-demand rates of every Bedrock model in the Regions given, and leaves out batch, flex, priority, global, long-context and one-hour cache-write rates, as the module counts standard rates. A model listed in only one Region applies to all of them. Where Regions disagree the higher price wins, so the limit does not under-count, and the script prints each disagreement. The keys come from the Price List: a key that is in no model ID you call does nothing.

The file has no `default` entry. Add it in your configuration, set to the most expensive model you allow:

```hcl
  prices = merge(jsondecode(file("${path.module}/prices.json")), {
    default = { input = 12.00, output = 60.00 }
  })
```

The Price List API answers only in us-east-1 and only to commercial credentials, GovCloud Regions included. The caller needs `pricing:GetProducts`. The file holds only numbers, because `prices` is `map(map(number))`; the script prints where they came from and when the Price List published them.

`prices/aws-us-gov.json` in this repository is the file for us-gov-east-1 and us-gov-west-1. The `prices` workflow regenerates it every Monday and opens a pull request when a price changes. To run it in a fork:

- set the repository variable `PRICING_ROLE_ARN` to a role in a commercial account that trusts `token.actions.githubusercontent.com` for this repository and allows `pricing:GetProducts`
- allow GitHub Actions to create pull requests, in Settings > Actions > General

A pull request opened by the workflow's token does not start `ci`. Close and reopen it to run the checks.

## Who is limited, and how

| Caller | Counted as | Limited by | Blocked with |
|---|---|---|---|
| A session in a role matching `human_role_patterns` (default: Identity Center roles) | human, `user:<session>` | `human_limit_usd` | `aws:userid` ends in `:<session>` |
| Any other role | workload, `role:<role>` | `workload_limit_usd`, default twice the human limit | `aws:PrincipalArn` is the role |
| An IAM user | workload, `iam-user:<name>` | `workload_limit_usd` | `aws:PrincipalArn` is the user |

Workloads are keyed by role because their session names change with every pod and task. Humans are keyed by session because Identity Center sets the session name to the user name, and many users share one permission set's role.

`limits` sets a limit for a named principal, and `exempt_patterns` leaves callers out entirely.

Mantle calls carry no caller in their metrics, only a project. `mantle_projects` maps each project ID to one of the keys above, and that principal's Mantle tokens count toward its limit:

```hcl
mantle_projects = {
  "proj_abc123" = "user:jane"
  "proj_def456" = "role:batch-api"
}
```

**A monthly budget, paced by the day.** With `period = "day"`, `monthly_budget_usd` replaces `human_limit_usd` with the budget divided by the business days in the current month, recomputed each run. Nobody can spend the month in a week, and a month of working days spends the budget. Weekends and holidays get the same daily limit; they are only left out of the count. With `period = "week"`, the limit is that same daily rate times the business days in the current week, so a week with a holiday warns lower and the weeks together spend the budget. `holidays` takes the dates that are not business days, and `scripts/holidays.py` writes a country's public holidays as JSON:

```hcl
  period             = "day"
  monthly_budget_usd = 250 # $11.90 a day in October 2026: 22 weekdays, less Columbus Day
  holidays           = [for h in jsondecode(file("${path.module}/holidays.json")) : h.date]
```

`limits` and overrides stay daily amounts. A period of `month` with a plain limit is the other choice: one monthly total, which a person can spend in a day.

**Raising a limit in an emergency** needs no apply. Write the overrides parameter, and the next run reads it:

```sh
aws ssm put-parameter --overwrite --name /bedrock-spend-limit/overrides \
  --value '{"role:app-api": {"limit_usd": 500, "until": "2026-10-15T00:00:00Z"}}'
```

**Email that nobody has to confirm.** `alert_emails` subscribes each address to the SNS topic, and SNS sends nothing to an address until it confirms that one subscription. For people outside the team, such as a customer's managers, `email` sends the same notices through SES from the automation's Region, to addresses that confirm nothing. The sender needs an SES identity (the address or its domain) that can send to them, and the automation may send only from that address. `exclude` leaves a principal's notes and spend out of these emails, for example a test user; a notice with nothing else in it is not sent. `include` works the other way: only the principals it lists go into these emails, so a principal added later, such as your own staff testing on the customer's role, stays out until you list it. The SNS topic still gets everything:

```hcl
  alert_emails = ["platform@example.com"]
  email = {
    from    = "Platform <no-reply@reports.example.com>"
    to      = ["manager@customer.example"]
    bcc     = ["platform@example.com"]
    exclude = ["user:test-user"]
  }
```

When the automation runs in an account with no verified identity, or one still in the SES sandbox, set `identity_arn` to a verified identity in another account in the same Region. That identity's sending authorization policy must allow the `role_arn` output to call `ses:SendEmail`.

With `include`, only the listed customer users appear:

```hcl
  email = {
    from    = "Platform <no-reply@reports.example.com>"
    to      = ["manager@customer.example"]
    include = ["user:alice", "user:bob"]
  }
```

**Attaching the block policy** is how the limit reaches a principal. `attach_to_roles` does it for IAM roles. For an Identity Center permission set, attach the policy by name in the permission set (`aws_ssoadmin_customer_managed_policy_attachment` with `policy_name` output), so the reserved role in each account gets it.

## What is hard to get right

**Blocks must end on their own.** Each deny carries `aws:CurrentTime` as its expiry. If the schedule stops, or the automation breaks, nobody stays blocked past the end of the period.

**Some deployments want to warn only.** With `enforcement = "warn"` the automation writes no deny statement and removes any still in the policy — useful when the limit is guidance for people who must not be locked out, like customer developers hosted in an account of yours. A principal past its limit gets one notice per period, and the limit's emails and SNS otherwise behave the same.

**A deny in a policy stops sessions that already exist.** IAM evaluates the policy on every request, so a block also stops a session that was issued hours ago, and a Bedrock API key made from one. Removing a permission set assignment would not: the session keeps working until it expires.

**The block policy has one owner.** Terraform creates it and then ignores its content. The automation writes each change as a new policy version, and removes the oldest when IAM's limit of five versions is reached.

**The schedule cannot be scoped to its document.** EventBridge targets the automation-definition ARN, and a denied start names the `document/<name>` ARN, but granting exactly that ARN, or the automation-definition, still fails at runtime and in the IAM policy simulator. The narrowest grant that works is SSM in the Region and account. `iam:PassRole` limits the schedule to passing the automation role, so any other document it could start runs with the schedule role's own two permissions. A failed start is silent: EventBridge counts a FailedInvocation and nothing else, so watch that metric.

**Logs Insights rejects an aggregate named like a field.** `stats sum(i) as i` fails with "Ephemeral field is already defined". The query names its sums apart from its fields.

**The usage that caused a block must not cause the next one.** With a block shorter than the period, the spend that caused it is still in the window when it ends. The automation counts that principal from the end of the block.

**IAM takes seconds to apply a change everywhere.** For the first few seconds after a block, a request can still get through. The worst-case overspend is one schedule interval plus that.

**Prices are not in the log.** Invocation records carry token counts, not cost. Long-context and one-hour cache-write rates are higher than the standard rates and the log does not say which applied, so the module counts standard rates. An unlisted model is priced at the `default` entry; set it to the most expensive model you allow.

**Invocation logging is account-wide, per Region.** One setting covers every caller in the Region. Exactly one stack must own it: if another one already sets it, point this module at that log group and do not use the submodule.

**Mantle is counted per project, not per caller.** Calls to `bedrock-mantle` (the OpenAI-compatible endpoint) do not reach the invocation logs. Their tokens are in CloudWatch under `AWS/BedrockMantle`, per project and model. `mantle_projects` names the owner of each project, and the owner's Mantle tokens count toward its limit. A block denies Mantle inference along with `bedrock`. Tokens in a project with no owner, `default` included, are listed in every notice and never blocked, because no one principal is known to have spent them. To make the owner the only caller, give each caller its own project and deny it every other project (the `mantle-attribution` submodule of terraform-aws-bedrock-observability outputs that policy).

**Mantle cache tokens are priced as input.** The Mantle metrics count input and output only.

**A Mantle series quiet for two weeks drops out.** CloudWatch lists a metric only if it had data in the last two weeks, so with `period = "month"`, tokens of a project and model unused for more than two weeks are not counted.

## Testing

```sh
terraform test                                    # plan-level checks, mocked provider
python3 -I tests/test_spend_limit.py              # the script's pure functions
python3 -I tests/test_prices.py                   # the price list parser, on saved Price List products
```
