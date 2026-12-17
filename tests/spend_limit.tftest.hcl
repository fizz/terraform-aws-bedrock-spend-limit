# Plan-level checks with a mocked provider: no credentials, no account.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111122223333"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_resource "aws_iam_policy" {
    override_during = plan
    defaults = {
      arn = "arn:aws:iam::111122223333:policy/test"
    }
  }

  mock_resource "aws_iam_role" {
    override_during = plan
    defaults = {
      arn = "arn:aws:iam::111122223333:role/test"
    }
  }

  mock_resource "aws_sns_topic" {
    override_during = plan
    defaults = {
      arn = "arn:aws:sns:us-east-1:111122223333:test"
    }
  }

  mock_resource "aws_ssm_parameter" {
    override_during = plan
    defaults = {
      arn = "arn:aws:ssm:us-east-1:111122223333:parameter/test"
    }
  }
}

variables {
  name    = "test"
  regions = ["us-east-1", "us-west-2"]
  prices = {
    "claude-sonnet-5-5" = { input = 2.4, output = 12 }
    "default"           = { input = 12, output = 60 }
  }
}

run "workload_limit_defaults_to_twice_the_human_limit" {
  command = plan

  variables {
    human_limit_usd = 30
  }

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.WorkloadLimitUsd == "60"
    error_message = "With no workload_limit_usd, workloads get twice the human limit."
  }
}

run "schedule_may_start_automations_in_its_region_and_account" {
  command = plan

  assert {
    condition     = jsondecode(aws_iam_role_policy.schedule.policy).Statement[0].Resource == "arn:aws:ssm:us-east-1:111122223333:*"
    error_message = "A document-scoped grant fails at runtime; the schedule needs the Region and account."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.schedule.policy).Statement[1].Resource == "arn:aws:iam::111122223333:role/test"
    error_message = "The schedule may pass only the automation role."
  }

  assert {
    condition     = aws_cloudwatch_event_target.schedule.arn == "arn:aws:ssm:us-east-1:111122223333:automation-definition/test:$DEFAULT"
    error_message = "The schedule targets the automation-definition."
  }
}

run "automation_may_query_every_region" {
  command = plan

  assert {
    condition = alltrue([
      for r in ["us-east-1", "us-west-2"] : contains(
        jsondecode(aws_iam_role_policy.automation.policy).Statement[0].Resource,
        "arn:aws:logs:${r}:111122223333:log-group:/aws/bedrock/invocations"
      )
    ])
    error_message = "The automation needs StartQuery on the log group in each Region."
  }
}

run "block_policy_starts_with_a_deny_that_matches_no_one" {
  command = plan

  assert {
    condition     = jsondecode(aws_iam_policy.blocks.policy).Statement[0].Condition.StringEquals["aws:userid"] == "no-principal-has-this-id"
    error_message = "The first version of the block policy must not block anyone."
  }
}

run "govcloud_arns" {
  command = plan

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  override_data {
    target = data.aws_region.current
    values = { region = "us-gov-east-1" }
  }

  variables {
    regions = ["us-gov-east-1", "us-gov-west-1"]
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.schedule.policy).Statement[0].Resource == "arn:aws-us-gov:ssm:us-gov-east-1:111122223333:*"
    error_message = "ARNs use the partition the account is in."
  }

  assert {
    condition = contains(
      jsondecode(aws_iam_role_policy.automation.policy).Statement[0].Resource,
      "arn:aws-us-gov:logs:us-gov-west-1:111122223333:log-group:/aws/bedrock/invocations"
    )
    error_message = "Log group ARNs use the partition the account is in."
  }
}

run "prices_need_a_default" {
  command = plan

  variables {
    prices = { "claude-sonnet-5-5" = { input = 2.4, output = 12 } }
  }

  expect_failures = [var.prices]
}

run "generated_prices_file_is_a_valid_prices_input" {
  command = plan

  variables {
    prices = merge(jsondecode(file("prices/aws-us-gov.json")), { default = { input = 12, output = 60 } })
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.PricesJson)["claude-opus-5-5"].input == 4.8
    error_message = "The generated file passes through to the script."
  }
}

run "period_is_checked" {
  command = plan

  variables {
    period = "fortnight"
  }

  expect_failures = [var.period]
}

run "attach_to_roles" {
  command = plan

  variables {
    attach_to_roles = ["app", "worker"]
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.blocks) == 2
    error_message = "Each named role gets the block policy."
  }
}

run "pacing_passes_the_budget_and_holidays" {
  command = plan

  variables {
    monthly_budget_usd = 250
    holidays           = ["2026-10-12"]
  }

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.MonthlyBudgetUsd == "250"
    error_message = "The script needs the monthly budget to pace it."
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.HolidaysJson) == ["2026-10-12"]
    error_message = "The script needs the holidays to count business days."
  }

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.WorkloadLimitUsd == ""
    error_message = "With pacing and no workload_limit_usd, the script doubles the paced limit."
  }
}

run "pacing_needs_a_daily_period" {
  command = plan

  variables {
    monthly_budget_usd = 250
    period             = "month"
  }

  expect_failures = [aws_ssm_document.spend_limit]
}

run "holidays_are_dates" {
  command = plan

  variables {
    holidays = ["Oct 12"]
  }

  expect_failures = [var.holidays]
}

run "email_is_off_by_default" {
  command = plan

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.EmailJson == ""
    error_message = "Without email, the script sends no email."
  }

  assert {
    condition     = !contains([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s.Sid], "Email")
    error_message = "Without email, the automation gets no SES permission."
  }
}

run "email_passes_inclusions" {
  command = plan

  variables {
    email = {
      from    = "Reports <no-reply@reports.example.com>"
      to      = ["a@example.org"]
      include = ["user:alice"]
    }
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.EmailJson).include == ["user:alice"]
    error_message = "include reaches the script as a list."
  }
}

run "email_passes_recipients_and_exclusions" {
  command = plan

  variables {
    email = {
      from    = "Reports <no-reply@reports.example.com>"
      to      = ["a@example.org"]
      bcc     = ["b@example.com"]
      exclude = ["user:test"]
    }
  }

  assert {
    condition = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.EmailJson) == {
      from         = "Reports <no-reply@reports.example.com>"
      to           = ["a@example.org"]
      bcc          = ["b@example.com"]
      reply_to     = []
      exclude      = ["user:test"]
      include      = null
      identity_arn = null
    }
    error_message = "The script needs every email field, defaults included."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "Email"]).Condition.StringEquals["ses:FromAddress"] == "no-reply@reports.example.com"
    error_message = "The automation may send only from the bare sender address."
  }

  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "Email"]).Resource == [
      "arn:aws:ses:us-east-1:111122223333:identity/no-reply@reports.example.com",
      "arn:aws:ses:us-east-1:111122223333:identity/reports.example.com",
    ]
    error_message = "SES checks the sender's address identity or its domain identity, in the automation's Region."
  }
}

run "email_sends_through_another_accounts_identity" {
  command = plan

  variables {
    email = {
      from         = "Reports <no-reply@reports.example.com>"
      to           = ["a@example.org"]
      identity_arn = "arn:aws:ses:us-east-1:444455556666:identity/reports.example.com"
    }
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "Email"]).Resource == ["arn:aws:ses:us-east-1:444455556666:identity/reports.example.com"]
    error_message = "With identity_arn, the automation may send only through that identity."
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.EmailJson).identity_arn == "arn:aws:ses:us-east-1:444455556666:identity/reports.example.com"
    error_message = "identity_arn reaches the script."
  }
}

run "email_identity_arn_must_be_an_ses_identity" {
  command = plan

  variables {
    email = {
      from         = "no-reply@reports.example.com"
      to           = ["a@example.org"]
      identity_arn = "arn:aws:sns:us-east-1:444455556666:topic"
    }
  }

  expect_failures = [var.email]
}

run "email_needs_a_recipient" {
  command = plan

  variables {
    email = {
      from = "no-reply@example.com"
      to   = []
    }
  }

  expect_failures = [var.email]
}

run "email_from_is_an_address" {
  command = plan

  variables {
    email = {
      from = "Reports"
      to   = ["a@example.org"]
    }
  }

  expect_failures = [var.email]
}

run "mantle_projects_pass_owners_and_the_account" {
  command = plan

  variables {
    mantle_projects = { "proj_abc" = "user:jane", "proj_def" = "role:batch-api" }
  }

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.MantleProjectsJson == jsonencode({ "proj_abc" = "user:jane", "proj_def" = "role:batch-api" })
    error_message = "The automation must get the project owners."
  }

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.AccountId == "111122223333"
    error_message = "The automation must get the account, to build role ARNs for Mantle owners."
  }

  assert {
    condition     = contains(flatten([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s.Action]), "cloudwatch:GetMetricData")
    error_message = "The automation must read the Mantle token metrics."
  }
}

run "mantle_project_owner_is_a_principal_key" {
  command = plan

  variables {
    mantle_projects = { "proj_abc" = "arn:aws:iam::111122223333:role/x" }
  }

  expect_failures = [var.mantle_projects]
}

run "mantle_default_project_has_no_owner" {
  command = plan

  variables {
    mantle_projects = { "default" = "user:jane" }
  }

  expect_failures = [var.mantle_projects]
}

run "shared_total_is_off_by_default" {
  command = plan

  assert {
    condition     = jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.SharedTotalJson == ""
    error_message = "Without shared_total, the script writes to no table."
  }

  assert {
    condition = length([
      for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s
      if contains(["SharedTotalTable", "SharedTotalKey"], s.Sid)
    ]) == 0
    error_message = "Without shared_total, the automation gets no table or secret permission."
  }
}

run "shared_total_notifier_in_this_partition" {
  command = plan

  variables {
    shared_total = {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "111122223333"
      notify      = true
    }
  }

  assert {
    condition = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.SharedTotalJson) == {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "111122223333"
      secret_arn  = null
      notify      = true
    }
    error_message = "The script needs every shared_total field, defaults included."
  }

  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "SharedTotalTable"]) == {
      Sid      = "SharedTotalTable"
      Effect   = "Allow"
      Action   = ["dynamodb:PutItem", "dynamodb:Query"]
      Resource = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
    }
    error_message = "The notifier writes its rows and reads the period's, on the table only."
  }

  assert {
    condition     = !contains([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s.Sid], "SharedTotalKey")
    error_message = "In the table's partition, the role reaches the table and needs no key."
  }
}

run "shared_total_writer_only_writes" {
  command = plan

  variables {
    shared_total = {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "111122223333"
    }
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "SharedTotalTable"]).Action == ["dynamodb:PutItem"]
    error_message = "A writer may only put its own rows."
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.SharedTotalJson).notify == false
    error_message = "notify defaults to false, so a writer sends nothing."
  }
}

run "shared_total_across_partitions_uses_the_key" {
  command = plan

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  override_data {
    target = data.aws_region.current
    values = { region = "us-gov-east-1" }
  }

  variables {
    regions = ["us-gov-east-1"]
    shared_total = {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "111122223333"
      secret_arn  = "arn:aws-us-gov:secretsmanager:us-gov-east-1:111122223333:secret:bedrock-spend-writer-AbCdEf"
      notify      = true
    }
  }

  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s if s.Sid == "SharedTotalKey"]) == {
      Sid      = "SharedTotalKey"
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = "arn:aws-us-gov:secretsmanager:us-gov-east-1:111122223333:secret:bedrock-spend-writer-AbCdEf"
    }
    error_message = "Across partitions, the automation reads the one secret that holds the key."
  }

  assert {
    condition     = !contains([for s in jsondecode(aws_iam_role_policy.automation.policy).Statement : s.Sid], "SharedTotalTable")
    error_message = "A grant on a table in another partition does nothing; the key's IAM user grants the table."
  }

  assert {
    condition     = jsondecode(jsondecode(aws_ssm_document.spend_limit.content).mainSteps[0].inputs.InputPayload.SharedTotalJson).secret_arn == "arn:aws-us-gov:secretsmanager:us-gov-east-1:111122223333:secret:bedrock-spend-writer-AbCdEf"
    error_message = "secret_arn reaches the script."
  }
}

run "shared_total_across_partitions_needs_a_key" {
  command = plan

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  variables {
    shared_total = {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "111122223333"
    }
  }

  expect_failures = [aws_iam_role_policy.automation]
}

run "shared_total_table_arn_is_a_table" {
  command = plan

  variables {
    shared_total = {
      table_arn   = "arn:aws:s3:::bedrock-spend-shared"
      writer_name = "111122223333"
    }
  }

  expect_failures = [var.shared_total]
}

run "shared_total_writer_name_has_no_separator" {
  command = plan

  variables {
    shared_total = {
      table_arn   = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"
      writer_name = "a#b"
    }
  }

  expect_failures = [var.shared_total]
}
