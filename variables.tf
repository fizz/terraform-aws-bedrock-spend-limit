variable "name" {
  description = "Name for the policy, automation document, roles, schedule, topic and parameters."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]{1,64}$", var.name))
    error_message = "name must be 1 to 64 letters, digits, '_', '.' or '-'."
  }
}

variable "regions" {
  description = "Regions whose Bedrock invocation logs count toward the limit. The automation runs in the provider's Region and queries each of these."
  type        = list(string)

  validation {
    condition     = length(var.regions) > 0
    error_message = "regions needs at least one Region."
  }
}

variable "log_group_name" {
  description = "The Bedrock invocation log group, with the same name in every Region. Invocation logging must already deliver to CloudWatch Logs there; the invocation-logging submodule sets it up."
  type        = string
  default     = "/aws/bedrock/invocations"
}

variable "period" {
  description = "The spend window, in UTC: day, week (from Monday) or month."
  type        = string
  default     = "day"

  validation {
    condition     = contains(["day", "week", "month"], var.period)
    error_message = "period must be day, week or month."
  }
}

variable "human_limit_usd" {
  description = "Default spend per human per period, in USD."
  type        = number
  default     = 50
}

variable "monthly_budget_usd" {
  description = "Spend per human per calendar month, in USD, paced at one daily rate: for period = day, the budget divided by the month's business days, every day; for period = week, that rate times the week's business days. Needs period = day or week, and replaces human_limit_usd. Null turns pacing off."
  type        = number
  default     = null

  validation {
    condition     = var.monthly_budget_usd == null || try(var.monthly_budget_usd > 0, false)
    error_message = "monthly_budget_usd must be greater than 0."
  }
}

variable "holidays" {
  description = "Dates (YYYY-MM-DD) that are not business days, for monthly_budget_usd. scripts/holidays.py writes a country's public holidays as JSON."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for d in var.holidays : can(regex("^\\d{4}-\\d{2}-\\d{2}$", d))])
    error_message = "Each holiday must be a date in YYYY-MM-DD form."
  }
}

variable "workload_limit_usd" {
  description = "Default spend per workload role or IAM user per period, in USD. Null means twice the human limit, the paced daily limit included."
  type        = number
  default     = null
}

variable "limits" {
  description = "Limits in USD for named principals, keyed user:<session name>, role:<role name> or iam-user:<user name>. These replace the defaults."
  type        = map(number)
  default     = {}
}

variable "warn_at" {
  description = "Fractions of the limit that send a warning, once per period."
  type        = list(number)
  default     = [0.5, 0.8]

  validation {
    condition     = alltrue([for f in var.warn_at : f > 0 && f < 1])
    error_message = "Each warn_at value must be between 0 and 1."
  }
}

variable "warn_on_pace" {
  description = "Send a warn_at warning only when the spend so far, at its rate so far, ends the period over the limit. Half the limit spent with three quarters of the week gone is on track and sends nothing. Reaching the limit always notifies."
  type        = bool
  default     = false
}

variable "block_minutes" {
  description = "How long a block lasts. 0 blocks until the period ends. Has no effect when enforcement = warn."
  type        = number
  default     = 0
}

variable "enforcement" {
  description = "What happens when a principal passes its limit: \"block\" denies Bedrock until the block ends, \"warn\" sends a notice, never denies, and removes any deny statements still in the policy."
  type        = string
  default     = "block"

  validation {
    condition     = contains(["block", "warn"], var.enforcement)
    error_message = "enforcement must be block or warn."
  }
}

variable "human_role_patterns" {
  description = "Regular expressions on the role name. A session in a matching role is a human, limited by session name. Any other role is a workload, limited as a role."
  type        = list(string)
  default     = ["^AWSReservedSSO_"]
}

variable "exempt_patterns" {
  description = "Regular expressions on the caller ARN. A matching caller is never limited."
  type        = list(string)
  default     = []
}

variable "mantle_projects" {
  description = "Owner of each Bedrock Mantle project, by project ID: \"role:<name>\", \"user:<session>\" or \"iam-user:<name>\". Mantle tokens in an owned project count for the owner, and its block denies Mantle too. Tokens in any other project, default included, are reported in each notice and never blocked."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for v in values(var.mantle_projects) : can(regex("^(role|user|iam-user):[^:]+$", v))])
    error_message = "Each mantle_projects value is \"role:<name>\", \"user:<session>\" or \"iam-user:<name>\"."
  }

  validation {
    condition     = !contains(keys(var.mantle_projects), "default")
    error_message = "The default project has no single owner. Give each caller its own project instead."
  }
}

variable "prices" {
  description = "USD per 1M tokens, keyed by text in the model ID: input, output, and optionally cache_read and cache_write. The longest matching key wins. The \"default\" entry prices every other model."
  type        = map(map(number))

  validation {
    condition     = contains(keys(var.prices), "default")
    error_message = "prices needs a \"default\" entry. Set it to your most expensive model so an unlisted model cannot slip past the limit."
  }

  validation {
    condition     = alltrue([for k, v in var.prices : contains(keys(v), "input") && contains(keys(v), "output")])
    error_message = "Every prices entry needs input and output."
  }
}

variable "attach_to_roles" {
  description = "Names of IAM roles to attach the block policy to. For an Identity Center permission set, attach the policy by name in the permission set instead."
  type        = list(string)
  default     = []
}

variable "schedule_expression" {
  description = "How often the check runs. The worst-case overspend is one interval of usage."
  type        = string
  default     = "rate(5 minutes)"
}

variable "enabled" {
  description = "False stops the schedule. Blocks already in place still end at their expiry."
  type        = bool
  default     = true
}

variable "dry_run" {
  description = "True reports what would change, and writes nothing."
  type        = bool
  default     = false
}

variable "alert_emails" {
  description = "Addresses that get warnings, blocks and unblocks through the SNS topic. Each address must confirm the subscription. For addresses that must not have to confirm anything, use email."
  type        = list(string)
  default     = []
}

variable "email" {
  description = <<-EOT
    Sends warnings, blocks and unblocks through SES too, from the automation's Region.
    Recipients confirm nothing. from is an address, with or without a display name
    ("Name <a@example.com>"), on an SES identity (the address or its domain) that can
    send to the recipients. exclude takes principal keys (user:<session>, role:<role>,
    iam-user:<name>) whose notes and spend are left out of these emails. include, when
    set, takes the only principal keys whose notes and spend go into these emails; a
    principal added later stays out until it is listed. exclude applies too. A notice
    with no note left is not sent. The SNS topic still gets everything. Null sends no
    email. identity_arn, when set, is the ARN of the SES identity to send through, in
    another account in the same Region and partition: that identity's sending
    authorization policy must allow this automation's role (output role_arn). Use it
    when this account has no verified identity or is in the SES sandbox.
  EOT
  type = object({
    from         = string
    to           = list(string)
    bcc          = optional(list(string), [])
    reply_to     = optional(list(string), [])
    exclude      = optional(list(string), [])
    include      = optional(list(string))
    identity_arn = optional(string)
  })
  default = null

  validation {
    condition     = var.email == null ? true : can(regex("([^<>\\s]+@[^<>\\s]+)>?\\s*$", var.email.from))
    error_message = "email.from must be an address, optionally as \"Name <address>\"."
  }

  validation {
    condition     = var.email == null ? true : length(var.email.to) + length(var.email.bcc) > 0
    error_message = "email needs at least one address in to or bcc."
  }

  validation {
    condition     = try(var.email.identity_arn, null) == null ? true : can(regex("^arn:[^:]+:ses:[^:]+:\\d{12}:identity/.+$", var.email.identity_arn))
    error_message = "email.identity_arn must be an SES identity ARN."
  }
}

variable "shared_total" {
  description = <<-EOT
    One spend total across several accounts, through a DynamoDB table they share. Each
    run writes this account's spend per principal, and a heartbeat row, to table_arn.
    writer_name names this account in the table (its sort keys end in #writer_name);
    give each instance its own. secret_arn, in this account, holds an access key for
    the table's account as JSON {"access_key_id", "secret_access_key"}: set it when the
    table is in another partition, where no role can be assumed. Null uses this
    account's automation role. notify = false writes and sends nothing. notify = true,
    on one instance only, also reads the table and warns on each principal's spend
    summed across the accounts. Null turns the shared total off.
  EOT
  type = object({
    table_arn   = string
    writer_name = string
    secret_arn  = optional(string)
    notify      = optional(bool, false)
  })
  default = null

  validation {
    condition     = var.shared_total == null ? true : can(regex("^arn:[^:]+:dynamodb:[^:]+:\\d{12}:table/[A-Za-z0-9_.-]{3,255}$", var.shared_total.table_arn))
    error_message = "shared_total.table_arn must be a DynamoDB table ARN."
  }

  validation {
    condition     = var.shared_total == null ? true : can(regex("^[A-Za-z0-9_.-]{1,64}$", var.shared_total.writer_name))
    error_message = "shared_total.writer_name must be 1 to 64 letters, digits, '_', '.' or '-'."
  }

  validation {
    condition     = try(var.shared_total.secret_arn, null) == null ? true : can(regex("^arn:[^:]+:secretsmanager:[^:]+:\\d{12}:secret:.+$", var.shared_total.secret_arn))
    error_message = "shared_total.secret_arn must be a Secrets Manager secret ARN."
  }
}

variable "kms_key_id" {
  description = "KMS key for the topic. Null uses the AWS-managed SNS key."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags for every resource that takes them."
  type        = map(string)
  default     = {}
}
