"""The scripted tile check, with fake pages, S3 and sleep and real SQLite."""

from __future__ import annotations

import json
from collections import Counter

import boto3
import pytest
import requests
from moto import mock_aws

from nousergon_lib import console_figures
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV, key_for
from nousergon_lib.run_check import ATTENTION_EXIT


def figure(sql, *, label="Figure", page="index.md", unit="count", key="facts.json", **fields):
    return {"check": "script", "page": page, "label": label, "unit": unit,
            "sources": {"facts": key}, "sql": sql, **fields}


def tiles(*pairs):
    return json.dumps([{"label": label, "value": value, "tone": "ok"} for label, value in pairs])


@pytest.fixture
def console(tmp_path, monkeypatch):
    class Console:
        bucket = "example-bucket"
        check = "console-figures"
        pages = "https://example.invalid/pages"

        def __init__(self, s3):
            self.s3 = s3
            self.figures = tmp_path / "figures.json"
            self.text = {}
            self.status = {}
            self.reads = Counter()
            self.waits = []

        def put(self, key, document):
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(document).encode())

        def get(self, key):
            return json.loads(self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read())

        def page(self, method, url, **_kwargs):
            assert method == "GET"
            path = url.removeprefix(f"{self.pages}/")
            self.reads[path] += 1
            response = requests.Response()
            response.url = url
            response.status_code = self.status.get(path, 200 if path in self.text else 404)
            response._content = self.text.get(path, "not found").encode()
            response._content_consumed = True
            return response

        def run(self, *figures):
            self.figures.write_text(json.dumps({"about": "test", "figures": figures}), encoding="utf-8")
            return console_figures.main([
                "--figures", str(self.figures), "--pages", self.pages, "--bucket", self.bucket,
                "--publish", "--cadence-minutes", "5", "--grace-minutes", "1",
            ])

        def rows(self):
            return self.get(f"ops/checks/{self.check}/rows.json")["rows"]

        def verdict(self):
            return self.get(key_for(self.check))

    with mock_aws():
        monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
        monkeypatch.delenv("RUN_TOKEN", raising=False)
        monkeypatch.delenv("AE_PIPELINE_ROLE", raising=False)
        s3 = boto3.client("s3", region_name="us-east-1")
        fake = Console(s3)
        s3.create_bucket(Bucket=fake.bucket)
        fake.put("facts.json", {"rows": []})
        monkeypatch.setattr(requests, "request", fake.page)
        monkeypatch.setattr(console_figures, "sleep", fake.waits.append)
        yield fake


@pytest.mark.parametrize(("shown", "expected", "unit", "extra", "right"), [
    ("$771", 771.47, "usd", {}, True),
    ("$770", 771.47, "usd", {}, False),
    ("12.3%", 12.34, "pct", {}, True),
    ("$771", 770.92, "usd", {"tolerance": {"abs": 1, "rel": 0.005}}, True),
    ("$771", 700, "usd", {"tolerance": {"abs": 1, "rel": 0.005}}, False),
    ("$771", 768, "usd", {"tolerance": {"abs": 1, "rel": 0.005}}, True),
    ("-$5", -4.5, "usd", {}, True),
    ("1,234", 1234, "count", {}, True),
])
def test_rounding_and_configured_tolerance_do_not_report_correct_numbers_or_hide_wrong_ones(
    console, shown, expected, unit, extra, right,
):
    console.text["index.md"] = tiles(("Figure", shown))
    assert console.run(figure(f"SELECT {expected}", unit=unit, **extra)) == (0 if right else ATTENTION_EXIT)
    assert [(row["shown"], row["expected"]) for row in console.rows()] == ([] if right else [(shown, expected)])


@pytest.mark.parametrize(("shown", "sql", "unit"), [
    ("5 of", "SELECT 5, 12", "fraction"),
    ("40 error", "SELECT 40", "count"),
    ("at least 5 of 12", "SELECT 5, 12", "fraction"),
    ("12,34", "SELECT 1234", "count"),
    ("5/12", "SELECT 5, 13", "fraction"),
])
def test_number_prefixes_and_partial_fractions_do_not_pass(console, shown, sql, unit):
    console.text["index.md"] = tiles(("Figure", shown))
    assert console.run(figure(sql, unit=unit)) == ATTENTION_EXIT
    [row] = console.rows()
    assert row["outcome"] == "wrong"


@pytest.mark.parametrize("shown", ["5/12", "5 of 12"])
def test_both_fraction_spellings_compare_both_parts(console, shown):
    console.text["index.md"] = tiles(("Figure", shown))
    assert console.run(figure("SELECT 5, 12", unit="fraction")) == 0


def test_a_label_with_a_colon_is_not_mistaken_for_its_prefix(console):
    console.text["index.md"] = tiles(("Shipru: finished", "5"))
    assert console.run(figure("SELECT 5", label="Shipru: finished"), figure("SELECT NULL", label="Shipru")) == 1
    [row] = console.rows()
    assert (row["label"], row["outcome"]) == ("Shipru", "unread")


def test_colons_and_brackets_inside_text_are_compared_whole(console):
    console.text["index.md"] = tiles(("Figure", "status: [waiting] (green)"))
    assert console.run(figure("SELECT 'status: [waiting] (green)'", unit="text")) == 0
    assert console.run(figure("SELECT 'status: [waiting]'", unit="text")) == ATTENTION_EXIT
    assert console.rows()[0]["shown"] == "status: [waiting] (green)"


@pytest.mark.parametrize(("missing", "sql", "unit"), [
    ("–", "SELECT NULL", "count"), ("not known", "SELECT NULL", "usd"), ("– of –", "SELECT NULL, NULL", "fraction"),
])
def test_the_missing_marker_is_right_only_for_null_and_null_only_for_the_marker(console, missing, sql, unit):
    console.text["index.md"] = tiles(("Figure", missing))
    assert console.run(figure(sql, unit=unit)) == 0
    assert console.run(figure(sql.replace("NULL", "0"), unit=unit)) == ATTENTION_EXIT
    assert console.rows()[0]["shown"] == missing
    console.text["index.md"] = tiles(("Figure", "11 (unfinished"))
    assert console.run(figure(sql, unit=unit)) == ATTENTION_EXIT


@pytest.mark.parametrize("sql", ["SELECT 1 WHERE 0", "SELECT 1 UNION ALL SELECT 2", "SELECT 1, 2"])
def test_query_without_exactly_one_row_and_the_declared_width_is_unread(console, sql):
    console.text["index.md"] = tiles(("Figure", "1"))
    assert console.run(figure(sql)) == 1
    assert console.rows()[0]["outcome"] == "unread"


def test_a_document_without_rows_does_not_make_an_empty_table(console):
    console.put("facts.json", {"total": 0})
    console.text["home"] = tiles(("Document", "0"), ("Rows", "0"))
    document = figure("SELECT json_extract(j, '$.total') FROM facts_doc", label="Document", page="home")
    rows = figure("SELECT count(*) FROM facts", label="Rows", page="home")
    assert console.run(document, rows) == 1
    [row] = console.rows()
    assert (row["label"], row["outcome"], row["kind"]) == ("Rows", "unread", "unread")

    console.put("facts.json", {"total": 0, "rows": [{}]})
    assert console.run(document, rows) == ATTENTION_EXIT
    [row] = console.rows()
    assert (row["kind"], row["item"]) == ("wrong", "home: Rows")

    console.put("facts.json", {"total": 0, "rows": []})
    assert console.run(document, rows) == 0
    assert console.rows() == []


def test_a_moving_figure_recovers_and_a_persistent_mismatch_is_reported_once(console, monkeypatch):
    old = tiles(("Moving", "1"), ("Wrong", "1/2"))
    console.text["index.md"] = old
    console.put("facts.json", {"rows": [{"total": 8}]})

    def sleep(seconds):
        console.waits.append(seconds)
        console.text["index.md"] = tiles(("Moving", "2"), ("Wrong", "1/2"))
        console.put("facts.json", {"rows": [{"total": 2}]})

    monkeypatch.setattr(console_figures, "sleep", sleep)
    keys = []
    get = type(console.s3).get_object

    def record(client, **kwargs):
        keys.append(kwargs["Key"])
        return get(client, **kwargs)

    monkeypatch.setattr(type(console.s3), "get_object", record)
    monkeypatch.setattr(boto3, "client", lambda _: console.s3)
    assert console.run(figure("SELECT sum(value->>'total') FROM facts_doc, json_each(j, '$.rows')", label="Moving"),
                       figure("SELECT 2, 2", label="Wrong", unit="fraction")) == ATTENTION_EXIT
    assert keys == ["facts.json"] * 3
    assert console.reads == {"index.md": 3}
    assert console.waits == [60, 60]
    assert [(row["label"], row["outcome"], row["expected"]) for row in console.rows()] == [("Wrong", "wrong", [2, 2])]
    assert console.verdict()["rows"][0]["wrong"] == 1


def test_failed_page_and_s3_reads_only_make_their_own_figures_unread(console, capsys):
    console.text["index.md"] = tiles(("Good", "1"), ("Missing source", "1"))
    assert console.run(figure("SELECT 1", label="Good"),
                       figure("SELECT 1", label="Missing source", key="missing.json"),
                       figure("SELECT 1", label="Missing page", page="missing.md")) == 1
    rows = console.rows()
    assert [(row["label"], row["outcome"]) for row in rows] == [
        ("Missing source", "unread"), ("Missing page", "unread"),
    ]
    assert "NoSuchKey at " in rows[0]["why"] and "missing.json" not in rows[0]["why"]
    assert "HTTPError at " in rows[1]["why"] and "example.invalid" not in rows[1]["why"]
    assert "2 unread" in console.verdict()["summary"]
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [log["reasons"] for log in logs if log["step"] == "unread"] == [{row["why"]: 1 for row in rows}]


def test_rehearsal_uses_its_sources_and_leaves_live_rows_alone(console, monkeypatch):
    from krepis.rehearsal import RUN_TOKEN_ENV, namespaced_key

    token = "rehearsal-example"
    monkeypatch.setenv(RUN_TOKEN_ENV, token)
    key = "data/facts.json"
    console.put(key, {"total": 5})
    console.put(namespaced_key(key, token), {"total": 7})
    console.text["index.md"] = tiles(("Figure", "7"))
    assert console.run(figure("SELECT json_extract(j, '$.total') FROM facts_doc", key=key),
                       {"check": "judged", "page": "not-read.md"}) == 0
    assert console.reads == {"index.md": 1}
    assert console.get(namespaced_key(key_for(console.check), token))["status"] == "ok"
    with pytest.raises(console.s3.exceptions.NoSuchKey):
        console.rows()


def test_the_wrong_summary_is_bounded_but_does_not_drop_rows(console):
    labels = [f"Figure {index}" for index in range(12)]
    console.text["index.md"] = tiles(*((label, "2") for label in labels))
    assert console.run(*(figure("SELECT 1", label=label) for label in labels)) == ATTENTION_EXIT
    [finding] = console.verdict()["findings"]
    assert finding["detail"].endswith("index.md: Figure 9 and 2 more")
    assert [row["label"] for row in console.rows()] == labels


def test_wrapped_tiles_are_compared_on_each_page(console):
    for page in ("home", "costs"):
        console.text[page] = json.dumps({"tiles": json.loads(tiles(("Figure", "1")))})
    assert console.run(figure("SELECT 1", page="home"), figure("SELECT 1", page="costs")) == 0
    assert console.run(figure("SELECT 1", page="home"), figure("SELECT 2", page="costs")) == ATTENTION_EXIT
    [row] = console.rows()
    assert (row["page"], row["outcome"], row["expected"]) == ("costs", "wrong", 2)


@pytest.mark.parametrize("document", [
    {"tiles": [{"label": "Figure", "value": ["private-value"]}]},
    {"tiles": [{"label": "Figure", "value": "1"}], "error": "private-value"},
])
def test_malformed_wrapped_tiles_report_the_read_failure_without_page_text(console, document, capsys):
    console.text["home"] = json.dumps(document)
    assert console.run(figure("SELECT 1", page="home"), figure("SELECT 2", page="home", label="Other")) == 1
    rows = console.rows()
    assert [row["outcome"] for row in rows] == ["unread", "unread"]
    verdict = console.verdict()
    assert "page: ValidationError at " in verdict["summary"]
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [log["reasons"] for log in logs if log["step"] == "unread"] == [{rows[0]["why"]: 2}]
    assert "private-value" not in json.dumps([rows, verdict, logs])


def test_a_partial_http_response_cannot_pass_even_if_it_contains_the_tile(console):
    console.text["index.md"] = tiles(("Figure", "1"))
    console.status["index.md"] = 206
    assert console.run(figure("SELECT 1")) == 1
    assert console.rows()[0]["outcome"] == "unread"


def test_duplicate_tiles_cannot_pass_even_when_they_show_the_same_value(console):
    console.text["index.md"] = tiles(("Figure", "1"), ("Figure", "1"))
    assert console.run(figure("SELECT 1")) == 1
    assert console.rows()[0]["outcome"] == "unread"


@pytest.mark.parametrize("row", [figure("SELECT 1", tolerence="private-value"),
                                 figure("SELECT 1", tolerance={"abs": "1"}),
                                 figure("SELECT 'ready'", unit="text", tolerance={"abs": 0})])
def test_invalid_script_fields_refuse_the_whole_list_before_publishing_ok(console, row):
    console.text["index.md"] = tiles(("Good", "1"))
    assert console.run(figure("SELECT 1", label="Good"), row) == 1
    assert console.reads == {}
    verdict = console.verdict()
    assert verdict["status"] == "error"
    assert "ValidationError at " in verdict["summary"] and "private-value" not in verdict["summary"]
    assert "rows" not in verdict
    with pytest.raises(console.s3.exceptions.NoSuchKey):
        console.rows()
