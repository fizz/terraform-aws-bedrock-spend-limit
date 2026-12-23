"""Unit tests for the pure parts of spend_limit.py. No AWS calls.

Run: python3 -m unittest discover -s tests
"""

import datetime as dt
import importlib.util
import json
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

# The price keys come from scripts/prices.py, so the two are tested together as well.
_prices_spec = importlib.util.spec_from_file_location(
    "prices", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "prices.py"
)
pr = importlib.util.module_from_spec(_prices_spec)
_prices_spec.loader.exec_module(pr)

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

    def test_a_dotted_key_prices_a_dashed_model(self):
        prices = {"gpt-5.6-terra": {"input": 2.2, "output": 13.2}, "default": PRICES["default"]}
        row = {"modelId": "us.openai.gpt-5-6-terra", "in_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, prices), 2.2)

    def test_a_dashed_key_prices_a_dotted_model(self):
        prices = {"gpt-5-6-terra": {"input": 2.2, "output": 13.2}, "default": PRICES["default"]}
        row = {"modelId": "us.openai.gpt-5.6-terra", "in_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, prices), 2.2)

    def test_an_inference_profile_prefix_still_prices(self):
        prices = {"gpt-5.6-terra": {"input": 2.2, "output": 13.2}, "default": PRICES["default"]}
        row = {"modelId": "us.openai.gpt-5.6-terra", "out_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, prices), 13.2)

    def test_a_generated_key_prices_the_model_it_came_from(self):
        # scripts/prices.py writes the keys that this script looks up, so a key it
        # generates has to find its own model. The two disagreed on the dot in a
        # version until flatten(), and every OpenAI model took the default price.
        for name, model_id in (
            ("GPT-5.6 Terra", "us.openai.gpt-5.6-terra"),
            ("GPT-6 Luna", "us.openai.gpt-6-luna"),
            ("Claude Sonnet 5.5", "us-gov.anthropic.claude-sonnet-5-5"),
        ):
            with self.subTest(name):
                key = pr.key_for("AmazonBedrockFoundationModels", {"model": name}, "")
                prices = {key: {"input": 1.0, "output": 2.0}, "default": PRICES["default"]}
                row = {"modelId": model_id, "in_tokens": "1000000"}
                self.assertAlmostEqual(sl.price(row, prices), 1.0)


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
        p = {"key": "user:robin", "kind": "human", "name": "robin"}
        self.assertEqual(
            sl.warning(p, 28.92, 56.82, 0.75, "week"),
            "user:robin is under pace: 51% spent, 75% of the week gone. At this rate: about $38.56 of $56.82 by the end of the week.",
        )
        self.assertTrue(sl.warning(p, 50.0, 56.82, 0.5, "week").startswith("user:robin is over pace: 88% spent"))

    def test_spend_is_a_table_with_the_pace(self):
        text = sl.notice(
            [("user:robin", "x")], "", "week", {"user:robin": 28.92, "user:omar": 21.41},
            limits={"user:robin": 56.82, "user:omar": 56.82}, elapsed=0.75,
        )
        self.assertEqual(
            text.split("\n")[1:],
            [
                "",
                "Spend this week, 75% of the week gone (USD):",
                "  principal    spent       of limit  on pace for",
                "  user:robin  $28.92  51% of $56.82       $38.56",
                "  user:omar   $21.41  38% of $56.82       $28.55",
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


class SharedTotal(unittest.TestCase):
    WEEK = (dt.datetime(2026, 12, 14, tzinfo=UTC), dt.datetime(2026, 12, 21, tzinfo=UTC))
    NOW = dt.datetime(2026, 12, 17, 17, 40, tzinfo=UTC)
    GOV, OWN, COM = "123456789012", "111122223333", "444455556666"

    def items(self, writer, spend, now=None):
        return sl.shared_items(spend, writer, *self.WEEK, now or self.NOW)

    def test_one_row_per_principal_then_the_heartbeat(self):
        items = self.items(self.OWN, {"user:robin": 28.92})
        self.assertEqual(
            items,
            [
                {
                    "period": {"S": "2026-12-14T00:00:00+00:00"},
                    "entry": {"S": "user:robin#111122223333"},
                    "spend_usd": {"N": "28.920000"},
                    "updated_at": {"S": "2026-12-17T17:40:00Z"},
                    "ttl": {"N": str(int(dt.datetime(2027, 1, 25, tzinfo=UTC).timestamp()))},
                },
                {
                    "period": {"S": "2026-12-14T00:00:00+00:00"},
                    "entry": {"S": "#heartbeat#111122223333"},
                    "updated_at": {"S": "2026-12-17T17:40:00Z"},
                    "ttl": {"N": str(int(dt.datetime(2027, 1, 25, tzinfo=UTC).timestamp()))},
                },
            ],
        )

    def test_nobody_spent_still_writes_the_heartbeat(self):
        self.assertEqual([i["entry"]["S"] for i in self.items(self.COM, {})], ["#heartbeat#444455556666"])

    def test_rows_read_back_per_writer(self):
        per_writer, beats = sl.parse_shared(
            self.items(self.GOV, {"user:robin": 1.5}) + self.items(self.COM, {"user:robin": 2.25, "user:omar": 0.5})
        )
        self.assertEqual(per_writer, {self.GOV: {"user:robin": 1.5}, self.COM: {"user:robin": 2.25, "user:omar": 0.5}})
        self.assertEqual(beats, {self.GOV: self.NOW, self.COM: self.NOW})

    def test_spend_sums_across_accounts_with_a_breakdown(self):
        per_writer = {
            self.GOV: {"user:robin": 1.5},
            self.COM: {"user:robin": 2.25, "user:omar": 0.0},
            self.OWN: {"user:robin": 999.0},  # this account's stale row: this run's spend wins
        }
        totals, breakdown = sl.combine_shared(per_writer, self.OWN, {"user:robin": 10.0, "user:dana": 3.0})
        self.assertEqual(totals, {"user:robin": 13.75, "user:dana": 3.0})
        self.assertEqual(
            breakdown,
            {"user:robin": {self.GOV: 1.5, self.COM: 2.25, self.OWN: 10.0}, "user:dana": {self.OWN: 3.0}},
        )

    def test_heartbeat_older_than_15_minutes_is_stale(self):
        beats = {
            self.GOV: self.NOW - dt.timedelta(minutes=16),
            self.COM: self.NOW - dt.timedelta(minutes=14),
            self.OWN: self.NOW - dt.timedelta(hours=3),  # the reader's own beat never counts
        }
        self.assertEqual(sl.stale_writers(beats, self.NOW, self.OWN), [(self.GOV, self.NOW - dt.timedelta(minutes=16))])

    def test_stale_line_names_the_writer_and_the_time(self):
        self.assertEqual(
            sl.stale_line(self.GOV, dt.datetime(2026, 12, 17, 9, 5, tzinfo=UTC)),
            "shared total: the counter in 123456789012 stopped. Its spend is as of 2026-12-17 09:05 UTC, its last heartbeat.",
        )

    def test_unavailable_line_says_so(self):
        line = sl.unavailable_line(self.OWN, "AccessDeniedException")
        self.assertTrue(line.startswith("shared total unavailable (AccessDeniedException)"))
        self.assertIn("only the spend in 111122223333", line)

    def test_previous_week(self):
        self.assertEqual(sl.previous_period_start("week", self.WEEK[0]), dt.datetime(2026, 12, 7, tzinfo=UTC))


class SharedNotice(unittest.TestCase):
    breakdown = {"user:robin": {"111122223333": 20.0, "444455556666": 8.92}, "user:omar": {"123456789012": 21.41}}
    spend = {"user:robin": 28.92, "user:omar": 21.41}

    def test_a_breakdown_line_under_each_developer(self):
        text = sl.notice(
            [("user:robin", "x")], "", "week", self.spend,
            limits={"user:robin": 56.82, "user:omar": 56.82}, elapsed=0.75, breakdown=self.breakdown,
        )
        self.assertEqual(
            text.split("\n")[1:],
            [
                "",
                "Spend this week, 75% of the week gone (USD):",
                "  principal    spent       of limit  on pace for",
                "  user:robin  $28.92  51% of $56.82       $38.56",
                "      by account: 111122223333 $20.00, 444455556666 $8.92",
                "  user:omar   $21.41  38% of $56.82       $28.55",
                "      by account: 123456789012 $21.41",
            ],
        )

    def test_breakdown_without_limits(self):
        text = sl.notice([("user:robin", "x")], "", "week", self.spend, breakdown=self.breakdown)
        self.assertEqual(
            text.split("\n")[3:5],
            ["  user:robin: $28.92", "      by account: 111122223333 $20.00, 444455556666 $8.92"],
        )

    def test_header_goes_first(self):
        header = [sl.unavailable_line("111122223333", "timeout")]
        text = sl.notice([("user:robin", "x")], "", "week", self.spend, header=header)
        self.assertTrue(text.startswith("shared total unavailable (timeout)"))
        self.assertEqual(text.split("\n")[1], "x")

    def test_header_alone_sends_nothing(self):
        self.assertIsNone(sl.notice([], "", "week", self.spend, header=["shared total unavailable (timeout)"]))

    def test_excluded_developer_takes_its_breakdown_with_it(self):
        text = sl.notice([("user:robin", "x")], "", "week", self.spend, {"user:omar"}, breakdown=self.breakdown)
        self.assertNotIn("123456789012", text)


class Deliveries(unittest.TestCase):
    EMAIL = {"from": "a@example.com", "to": ["b@example.org"]}

    def test_a_writer_sends_nothing(self):
        self.assertEqual(sl.deliveries("text", "text", "arn:aws:sns:us-east-1:1:t", self.EMAIL, False), [])

    def test_the_notifier_sends_to_both(self):
        self.assertEqual(
            sl.deliveries("text", "text", "arn:aws:sns:us-east-1:1:t", self.EMAIL, True),
            [("sns", "text"), ("ses", "text")],
        )

    def test_nothing_to_say_sends_nothing(self):
        self.assertEqual(sl.deliveries(None, None, "arn:aws:sns:us-east-1:1:t", self.EMAIL, True), [])


class FakeClient:
    """Answers the calls the handler makes, and records them."""

    def __init__(self, name, calls, table):
        self.name, self.calls, self.table = name, calls, table

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args, **kwargs):
            self.calls.append((self.name, method, kwargs))
            answer = getattr(type(self), "_" + method, None)
            return answer(self, **kwargs) if answer else {}
        return call

    def _get_parameter(self, Name):
        return {"Parameter": {"Value": "{}"}}

    def _get_policy(self, PolicyArn):
        return {"Policy": {"DefaultVersionId": "v1"}}

    def _get_policy_version(self, PolicyArn, VersionId):
        return {"PolicyVersion": {"Document": {"Statement": [sl.PLACEHOLDER]}}}

    def _start_query(self, **kwargs):
        return {"queryId": "q"}

    def _get_query_results(self, queryId):
        arn = "arn:aws:sts::111122223333:assumed-role/AWSReservedSSO_Dev_x/robin"
        return {"status": "Complete", "results": [[
            {"field": "principal", "value": arn}, {"field": "modelId", "value": "x"},
            {"field": "in_tokens", "value": "5000000"},
        ]]}

    def get_paginator(self, op):
        return types.SimpleNamespace(paginate=lambda **kw: [{"Metrics": []}])

    def _query(self, **kwargs):
        if self.table is None:
            raise RuntimeError("AccessDeniedException")
        prefix = kwargs["ExpressionAttributeValues"].get(":e", {}).get("S", "")
        return {"Items": [i for i in self.table if i["entry"]["S"].startswith(prefix)]}


class SharedHandler(unittest.TestCase):
    """The run end to end, with every AWS client faked."""

    def run_handler(self, shared, table=()):
        calls = []
        fake = types.SimpleNamespace(client=lambda name, region_name=None: FakeClient(name, calls, table))
        saved, sl.boto3 = sl.boto3, fake
        try:
            out = sl.handler(
                {
                    "Name": "t", "Period": "week", "Enforcement": "warn", "BlockMinutes": "0",
                    "HumanLimitUsd": "50", "LimitsJson": "{}", "WarnAtJson": "[0.5]",
                    "PricesJson": '{"default": {"input": 12, "output": 60}}',
                    "HumanPatternsJson": '["^AWSReservedSSO_"]', "ExemptPatternsJson": "[]",
                    "Partition": "aws", "AccountId": "111122223333", "Regions": "us-east-1",
                    "LogGroup": "g", "PolicyArn": "p", "StateParameter": "s", "OverrideParameter": "o",
                    "TopicArn": "arn:aws:sns:us-east-1:111122223333:t",
                    "EmailJson": '{"from": "a@example.com", "to": ["b@example.org"], "bcc": [], "reply_to": []}',
                    "SharedTotalJson": json.dumps(shared) if shared else "",
                    "DryRun": "false",
                },
                None,
            )
        finally:
            sl.boto3 = saved
        return out, calls

    TABLE = "arn:aws:dynamodb:us-east-1:444455556666:table/bedrock-spend-shared"

    def test_writer_writes_its_rows_and_sends_nothing(self):
        out, calls = self.run_handler({"table_arn": self.TABLE, "writer_name": "w1", "notify": False})
        self.assertEqual(out["spend"], {"user:robin": 60.0})
        self.assertTrue(out["notes"], "the spend crossed a threshold, so there was something to say")
        puts = [c[2]["Item"]["entry"]["S"] for c in calls if c[1] == "put_item"]
        self.assertEqual(puts, ["user:robin#w1", "#heartbeat#w1"])
        self.assertFalse([c for c in calls if c[0] in ("sns", "sesv2")])
        self.assertFalse([c for c in calls if c[1] == "query"])

    def test_notifier_warns_on_the_combined_total(self):
        now = dt.datetime.now(UTC)
        start, end = sl.period_bounds("week", now)
        table = sl.shared_items({"user:robin": 15.0, "user:omar": 2.0}, "w2", start, end, now)
        out, calls = self.run_handler({"table_arn": self.TABLE, "writer_name": "w1", "notify": True}, table)
        self.assertEqual(out["spend"], {"user:robin": 75.0, "user:omar": 2.0})
        sent = [c[2]["Message"] for c in calls if c[0] == "sns"]
        self.assertEqual(len(sent), 1)
        self.assertIn("by account: w1 $60.00, w2 $15.00", sent[0])
        self.assertNotIn("unavailable", sent[0])

    def test_notifier_names_a_stopped_counter(self):
        now = dt.datetime.now(UTC)
        start, end = sl.period_bounds("week", now)
        table = sl.shared_items({"user:robin": 1.0}, "w2", start, end, now - dt.timedelta(minutes=20))
        out, calls = self.run_handler({"table_arn": self.TABLE, "writer_name": "w1", "notify": True}, table)
        self.assertEqual(out["sharedTotal"]["stale"], ["w2"])
        self.assertIn("the counter in w2 stopped", [c for c in calls if c[0] == "sns"][0][2]["Message"])

    def test_unreachable_table_falls_back_to_own_spend(self):
        out, calls = self.run_handler({"table_arn": self.TABLE, "writer_name": "w1", "notify": True}, None)
        self.assertEqual(out["spend"], {"user:robin": 60.0})
        message = [c for c in calls if c[0] == "sns"][0][2]["Message"]
        self.assertTrue(message.startswith("shared total unavailable (AccessDeniedException)"))

    def test_without_a_shared_total_nothing_touches_a_table(self):
        out, calls = self.run_handler(None)
        self.assertIsNone(out["sharedTotal"])
        self.assertFalse([c for c in calls if c[0] == "dynamodb"])
        self.assertEqual(len([c for c in calls if c[0] == "sns"]), 1)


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
