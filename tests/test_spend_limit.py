"""Unit tests for the pure parts of spend_limit.py. No AWS calls.

Run: python3 -m unittest discover -s tests
"""

import datetime as dt
import importlib.util
import pathlib
import sys
import types
import unittest

# The script imports boto3 at module level. The functions under test never call it.
sys.modules.setdefault("boto3", types.ModuleType("boto3"))
_spec = importlib.util.spec_from_file_location(
    "spend_limit", pathlib.Path(__file__).resolve().parent.parent / "spend_limit.py"
)
sl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sl)

UTC = dt.timezone.utc
HUMAN = [r"^AWSReservedSSO_"]
PRICES = {
    "claude-sonnet-5-5": {"input": 2.4, "output": 12, "cache_read": 0.12, "cache_write": 3},
    "claude-sonnet-5": {"input": 2.4, "output": 12, "cache_read": 0.24, "cache_write": 3},
    "gpt-oss-20b": {"input": 0.084, "output": 0.36},
    "default": {"input": 12, "output": 60, "cache_read": 0.3, "cache_write": 15},
}


class PeriodBounds(unittest.TestCase):
    now = dt.datetime(2026, 10, 14, 17, 30, tzinfo=UTC)  # a Wednesday

    def test_day(self):
        self.assertEqual(
            sl.period_bounds("day", self.now),
            (dt.datetime(2026, 10, 14, tzinfo=UTC), dt.datetime(2026, 10, 15, tzinfo=UTC)),
        )

    def test_week_starts_monday(self):
        self.assertEqual(
            sl.period_bounds("week", self.now),
            (dt.datetime(2026, 10, 12, tzinfo=UTC), dt.datetime(2026, 10, 19, tzinfo=UTC)),
        )

    def test_month_rolls_over_the_year(self):
        dec = dt.datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        self.assertEqual(
            sl.period_bounds("month", dec),
            (dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2027, 1, 1, tzinfo=UTC)),
        )


class Pacing(unittest.TestCase):
    october = dt.datetime(2026, 10, 14, 17, 30, tzinfo=UTC)  # 22 weekdays
    columbus = {dt.date(2026, 10, 12)}

    def test_weekdays_only(self):
        self.assertEqual(sl.business_days(self.october, set()), 22)

    def test_holiday_on_a_weekday_is_not_a_business_day(self):
        self.assertEqual(sl.business_days(self.october, self.columbus), 21)

    def test_holiday_on_a_weekend_changes_nothing(self):
        self.assertEqual(sl.business_days(self.october, {dt.date(2026, 10, 10)}), 22)

    def test_holidays_in_other_months_are_ignored(self):
        self.assertEqual(sl.business_days(self.october, {dt.date(2026, 11, 26)}), 22)

    def test_december_rolls_over_the_year(self):
        december = dt.datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        self.assertEqual(sl.business_days(december, {dt.date(2026, 12, 25)}), 22)

    def test_paced_limit_spreads_the_budget(self):
        limit, days = sl.paced_limit(250, self.october, self.columbus)
        self.assertAlmostEqual(limit, 250 / 21)
        self.assertEqual(days, 21)

    def test_paced_week_is_the_rate_times_the_weeks_business_days(self):
        # This Wednesday's week is Monday Oct 12 to Sunday Oct 18, with Columbus Day.
        limit, days = sl.paced_limit(250, self.october, self.columbus, "week")
        self.assertAlmostEqual(limit, 4 * (250 / 21))
        self.assertEqual(days, 4)

    def test_paced_week_without_a_holiday_has_five_days(self):
        now = dt.datetime(2026, 10, 28, 9, tzinfo=UTC)  # a Wednesday's week with no holiday in it
        limit, days = sl.paced_limit(250, now, self.columbus, "week")
        self.assertAlmostEqual(limit, 5 * (250 / 21))
        self.assertEqual(days, 5)

    def test_paced_week_ignores_non_weekdays(self):
        limit, days = sl.paced_limit(250, self.october, {dt.date(2026, 10, 13)}, "week")
        self.assertAlmostEqual(limit, 4 * (250 / 21))
        self.assertEqual(days, 4)

    def test_pacing_is_undefined_for_month(self):
        with self.assertRaises(ValueError):
            sl.paced_limit(250, self.october, set(), "month")


class Usd(unittest.TestCase):
    def test_cents_from_a_dollar_up(self):
        self.assertEqual(sl.usd(250), "$250.00")
        self.assertEqual(sl.usd(1234.5), "$1,234.50")

    def test_four_places_below_a_dollar(self):
        self.assertEqual(sl.usd(0.0238), "$0.0238")
        self.assertEqual(sl.usd(0.0731), "$0.0731")


class PrincipalOf(unittest.TestCase):
    def test_identity_center_user_is_human_keyed_by_session(self):
        p = sl.principal_of(
            "arn:aws-us-gov:sts::111122223333:assumed-role/AWSReservedSSO_Dev_abc123/jane.doe", HUMAN, []
        )
        self.assertEqual((p["key"], p["kind"]), ("user:jane.doe", "human"))

    def test_workload_is_keyed_by_role_not_session(self):
        a = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-acme-api/botocore-1", HUMAN, [])
        b = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-acme-api/botocore-2", HUMAN, [])
        self.assertEqual(a["key"], "role:tenant-acme-api")
        self.assertEqual(a["key"], b["key"])
        self.assertEqual(
            a["arns"],
            ["arn:aws:iam::111122223333:role/tenant-acme-api", "arn:aws:iam::111122223333:role/*/tenant-acme-api"],
        )

    def test_iam_user(self):
        p = sl.principal_of("arn:aws:iam::111122223333:user/ci/deployer", HUMAN, [])
        self.assertEqual((p["key"], p["arns"]), ("iam-user:deployer", ["arn:aws:iam::111122223333:user/ci/deployer"]))

    def test_exempt(self):
        arn = "arn:aws:sts::111122223333:assumed-role/break-glass/x"
        self.assertIsNone(sl.principal_of(arn, HUMAN, [r"/break-glass/"]))


class Price(unittest.TestCase):
    def test_longest_key_wins(self):
        row = {"modelId": "us-gov.anthropic.claude-sonnet-5-5", "in_tokens": "1000000", "cache_read_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, PRICES), 2.4 + 0.12)

    def test_unknown_model_is_priced_as_default(self):
        self.assertAlmostEqual(sl.price({"modelId": "nvidia.nemotron", "out_tokens": "1000000"}, PRICES), 60)

    def test_missing_cache_rate_falls_back_to_input(self):
        row = {"modelId": "openai.gpt-oss-20b-1:0", "cache_read_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, PRICES), 0.084)


class LimitFor(unittest.TestCase):
    now = dt.datetime(2026, 10, 14, 12, tzinfo=UTC)
    defaults = {"human": 50, "workload": 100}

    def test_default_by_kind(self):
        self.assertEqual(sl.limit_for({"key": "role:x", "kind": "workload"}, {}, {}, self.defaults, self.now), 100)

    def test_per_principal_limit(self):
        self.assertEqual(sl.limit_for({"key": "user:a", "kind": "human"}, {"user:a": 20}, {}, self.defaults, self.now), 20)

    def test_override_wins_until_it_expires(self):
        p = {"key": "role:acme", "kind": "workload"}
        live = {"role:acme": {"limit_usd": 500, "until": "2026-10-14T13:00:00Z"}}
        dead = {"role:acme": {"limit_usd": 500, "until": "2026-10-14T11:00:00Z"}}
        self.assertEqual(sl.limit_for(p, {"role:acme": 200}, live, self.defaults, self.now), 500)
        self.assertEqual(sl.limit_for(p, {"role:acme": 200}, dead, self.defaults, self.now), 200)


class DenyStatement(unittest.TestCase):
    until = dt.datetime(2026, 10, 15, tzinfo=UTC)

    def test_human_matches_the_session_and_expires(self):
        st = sl.deny_statement({"key": "user:jane.doe", "kind": "human", "name": "jane.doe"}, self.until)
        self.assertEqual(st["Condition"]["StringLike"], {"aws:userid": "*:jane.doe"})
        self.assertEqual(st["Condition"]["DateLessThan"], {"aws:CurrentTime": "2026-10-15T00:00:00Z"})
        self.assertIn("bedrock-mantle:CreateInference", st["Action"])
        self.assertRegex(st["Sid"], r"^Block[A-Za-z0-9]+$")

    def test_workload_matches_the_role_arn(self):
        p = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-acme-api/s", HUMAN, [])
        st = sl.deny_statement(p, self.until)
        self.assertEqual(st["Condition"]["ArnLike"]["aws:PrincipalArn"], p["arns"])

    def test_sids_differ_for_names_that_differ_only_in_punctuation(self):
        a = sl.deny_statement({"key": "user:a.b", "kind": "human", "name": "a.b"}, self.until)
        b = sl.deny_statement({"key": "user:a-b", "kind": "human", "name": "a-b"}, self.until)
        self.assertNotEqual(a["Sid"], b["Sid"])



class Warning(unittest.TestCase):
    def test_a_person_has_their_limit(self):
        p = {"key": "user:jane", "kind": "human"}
        self.assertEqual(sl.warning(p, 40.0, 50.0), "warning: user:jane spent $40.00, 80% of their $50.00 limit")

    def test_a_workload_has_its_limit(self):
        p = {"key": "role:batch-api", "kind": "workload"}
        self.assertEqual(sl.warning(p, 80.0, 100.0), "warning: role:batch-api spent $80.00, 80% of its $100.00 limit")


class Notice(unittest.TestCase):
    notes = [
        ("user:jane", "warning: user:jane spent $40.00, 80% of their $50.00 limit"),
        ("user:test", "blocked user:test until 2026-10-15 00:00 UTC: spent $5.10, limit $5.00"),
    ]
    spend = {"user:test": 5.1, "user:jane": 40.0, "user:testing": 1.0}

    def test_every_note_and_spend_ranked_by_amount(self):
        self.assertEqual(
            sl.notice(self.notes, "", "day", self.spend).split("\n"),
            [
                "warning: user:jane spent $40.00, 80% of their $50.00 limit",
                "blocked user:test until 2026-10-15 00:00 UTC: spent $5.10, limit $5.00",
                "",
                "Spend this day (USD):",
                "  user:jane: $40.00",
                "  user:test: $5.10",
                "  user:testing: $1.00",
            ],
        )

    def test_pacing_follows_the_notes(self):
        text = sl.notice(self.notes[:1], "Human daily limit: $50.00", "day", {})
        self.assertEqual(text.split("\n")[1], "Human daily limit: $50.00")

    def test_excluded_principal_is_left_out_by_key(self):
        text = sl.notice(self.notes, "", "day", self.spend, {"user:test"})
        self.assertNotIn("user:test ", text)
        self.assertNotIn("user:test:", text)
        self.assertIn("user:testing: $1.00", text)

    def test_nothing_to_send_when_only_excluded_notes(self):
        self.assertIsNone(sl.notice(self.notes[1:], "", "day", self.spend, {"user:test"}))

    def test_nothing_to_send_without_notes(self):
        self.assertIsNone(sl.notice([], "pacing", "day", self.spend))

    def test_only_included_principals_are_shown(self):
        text = sl.notice(self.notes, "", "day", self.spend, include={"user:jane"})
        self.assertEqual(
            text.split("\n"),
            [
                "warning: user:jane spent $40.00, 80% of their $50.00 limit",
                "",
                "Spend this day (USD):",
                "  user:jane: $40.00",
            ],
        )

    def test_nothing_to_send_when_only_notes_outside_include(self):
        self.assertIsNone(sl.notice(self.notes[1:], "", "day", self.spend, include={"user:jane"}))

    def test_empty_include_shows_nobody(self):
        self.assertIsNone(sl.notice(self.notes, "", "day", self.spend, include=set()))

    def test_exclude_applies_inside_include(self):
        text = sl.notice(self.notes, "", "day", self.spend, {"user:test"}, {"user:jane", "user:test"})
        self.assertNotIn("user:test", text)

    def test_unblock_by_sid_alone_is_never_excluded(self):
        notes = [(None, "unblocked BlockAbc, block ended 2026-10-15 00:00 UTC")]
        self.assertIsNotNone(sl.notice(notes, "", "day", {}, {"user:test"}))
        self.assertIsNotNone(sl.notice(notes, "", "day", {}, include=set()))


class MantleUnattributed(unittest.TestCase):
    notes = [("user:jane", "warning: user:jane spent $40.00, 80% of their $50.00 limit")]

    def test_unowned_project_spend_follows_principal_spend(self):
        text = sl.notice(self.notes, "", "day", {"user:jane": 40.0}, unattributed={"default": 12.5, "proj_b": 0.25})
        self.assertEqual(
            text.split("\n")[-4:],
            ["", "Mantle spend in projects with no owner (USD):", "  default: $12.50", "  proj_b: $0.2500"],
        )

    def test_unowned_spend_alone_sends_nothing(self):
        self.assertIsNone(sl.notice([], "", "day", {}, unattributed={"default": 12.5}))

    def test_unowned_spend_is_shown_inside_an_include_filter(self):
        text = sl.notice(self.notes, "", "day", {}, include={"user:jane"}, unattributed={"default": 1.0})
        self.assertIn("  default: $1.00", text)

    def test_zero_projects_are_left_out_and_the_section_with_them(self):
        text = sl.notice(self.notes, "", "day", {"user:jane": 40.0}, unattributed={"default": 0.0, "proj_a": 0.00001})
        self.assertNotIn("Mantle", text)
        text = sl.notice(self.notes, "", "day", {"user:jane": 40.0}, unattributed={"default": 0.0, "proj_a": 2.0})
        self.assertEqual(text.split("\n")[-2:], ["Mantle spend in projects with no owner (USD):", "  proj_a: $2.00"])


class Pace(unittest.TestCase):
    # Thursday 2026-12-17 17:36 UTC: Monday to Wednesday done, Thursday 73% done.
    THURSDAY = dt.datetime(2026, 12, 17, 17, 36, tzinfo=dt.timezone.utc)

    def test_week_counts_business_days(self):
        self.assertAlmostEqual(sl.elapsed_fraction("week", self.THURSDAY), (3 + 17.6 / 24) / 5)

    def test_weekend_counts_the_whole_week_gone(self):
        saturday = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(sl.elapsed_fraction("week", saturday), 1.0)

    def test_holiday_counts_nothing(self):
        # Christmas Friday 2026-12-25: Thursday noon is 3.5 of 4 business days.
        thursday = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)
        self.assertAlmostEqual(sl.elapsed_fraction("week", thursday, {dt.date(2026, 12, 25)}), 3.5 / 4)

    def test_day_counts_the_clock(self):
        self.assertAlmostEqual(sl.elapsed_fraction("day", self.THURSDAY), 17.6 / 24)

    def test_no_rate_before_the_period_starts(self):
        self.assertIsNone(sl.projected(10.0, 0.0))
        self.assertEqual(sl.projected(10.0, 0.5), 20.0)

    def test_warning_leads_with_pace(self):
        p = {"key": "user:colby", "kind": "human", "name": "colby"}
        self.assertEqual(
            sl.warning(p, 28.92, 56.82, 0.75, "week"),
            "user:colby is under pace: 51% spent, 75% of the week gone. At this rate: about $38.56 of $56.82 by the end of the week.",
        )
        self.assertTrue(sl.warning(p, 50.0, 56.82, 0.5, "week").startswith("user:colby is over pace: 88% spent"))

    def test_spend_is_a_table_with_the_pace(self):
        text = sl.notice(
            [("user:colby", "x")], "", "week", {"user:colby": 28.92, "user:gary": 21.41},
            limits={"user:colby": 56.82, "user:gary": 56.82}, elapsed=0.75,
        )
        self.assertEqual(
            text.split("\n")[1:],
            [
                "",
                "Spend this week, 75% of the week gone (USD):",
                "  principal    spent       of limit  on pace for",
                "  user:colby  $28.92  51% of $56.82       $38.56",
                "  user:gary   $21.41  38% of $56.82       $28.55",
            ],
        )


class PrincipalFromKey(unittest.TestCase):
    def test_user_is_human_by_session(self):
        self.assertEqual(
            sl.principal_from_key("user:jane", "aws", "111122223333"),
            {"key": "user:jane", "kind": "human", "name": "jane"},
        )

    def test_role_is_a_workload_with_the_same_arns_as_from_a_log(self):
        from_log = sl.principal_of("arn:aws-us-gov:sts::111122223333:assumed-role/batch-api/pod-1", HUMAN, [])
        self.assertEqual(sl.principal_from_key("role:batch-api", "aws-us-gov", "111122223333"), from_log)

    def test_iam_user_with_or_without_a_path(self):
        self.assertEqual(
            sl.principal_from_key("iam-user:ci", "aws", "111122223333")["arns"],
            ["arn:aws:iam::111122223333:user/ci", "arn:aws:iam::111122223333:user/*/ci"],
        )

    def test_unknown_kind_is_an_error(self):
        with self.assertRaises(ValueError):
            sl.principal_from_key("group:admins", "aws", "111122223333")


class MantleRows(unittest.TestCase):
    totals = {
        ("proj_a", "openai.gpt-5.6-luna"): {"InputTokens": 1_000_000, "OutputTokens": 100_000},
        ("default", "xai.grok-4.6"): {"InputTokens": 500},
    }

    def test_owned_and_unowned_rows(self):
        rows = sl.mantle_rows(self.totals, {"proj_a": "role:batch-api"})
        self.assertEqual(
            sorted(rows, key=lambda r: r[1]),
            [
                (None, "default", {"modelId": "xai.grok-4.6", "in_tokens": 500, "out_tokens": 0}),
                ("role:batch-api", "proj_a", {"modelId": "openai.gpt-5.6-luna", "in_tokens": 1_000_000, "out_tokens": 100_000}),
            ],
        )

    def test_rows_price_like_log_rows(self):
        owner, _, row = sl.mantle_rows(self.totals, {"proj_a": "role:batch-api"})[0]
        prices = {"gpt-5.6-luna": {"input": 0.264, "output": 1.584}, "default": {"input": 12, "output": 60}}
        self.assertAlmostEqual(sl.price(row, prices), 0.264 + 0.1584)

    def test_merge_sums_the_same_series_across_regions(self):
        merged = sl.merge_totals([
            {("p", "m"): {"InputTokens": 1.0}},
            {("p", "m"): {"InputTokens": 2.0, "OutputTokens": 3.0}, ("q", "m"): {"OutputTokens": 1.0}},
        ])
        self.assertEqual(merged, {("p", "m"): {"InputTokens": 3.0, "OutputTokens": 3.0}, ("q", "m"): {"OutputTokens": 1.0}})


class SendEmailTest(unittest.TestCase):
    EMAIL = {"from": "no-reply@reports.example.com", "to": ["a@example.org"], "bcc": [], "reply_to": []}

    def sent(self, email):
        calls = []
        client = types.SimpleNamespace(send_email=lambda **kw: calls.append(kw))
        boto3 = sys.modules["boto3"]
        saved = getattr(boto3, "client", None)
        boto3.client = lambda name: client
        try:
            sl._send_email(email, "subject", "body")
        finally:
            boto3.client = saved
        return calls[0]

    def test_own_account_identity_by_default(self):
        self.assertNotIn("FromEmailAddressIdentityArn", self.sent(self.EMAIL))

    def test_identity_arn_sends_through_that_identity(self):
        arn = "arn:aws:ses:us-east-1:444455556666:identity/reports.example.com"
        self.assertEqual(self.sent({**self.EMAIL, "identity_arn": arn})["FromEmailAddressIdentityArn"], arn)


if __name__ == "__main__":
    unittest.main()
