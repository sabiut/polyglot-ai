"""What is withheld from AWS output before an AI provider sees it.

Every secret here is made up. Each test names the place a real one would
sit, and checks both that it is gone and that what the model needs to be
useful (names, identifiers, the shape of the answer) is still there.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from polyglot_ai.core import aws_cli, aws_redact
from polyglot_ai.core.aws_redact import MARK, is_secret_name, sanitize


def _pretty(value) -> str:
    return json.dumps(value, indent=2)


# ── Lambda and its relatives: values with no shape ───────────────────

FUNCTION = {
    "FunctionName": "api-handler",
    "Runtime": "python3.12",
    "Role": "arn:aws:iam::123456789012:role/api-handler",
    "Environment": {
        "Variables": {
            # Nothing about this name or value says "secret".
            "FAVOURITE_COLOUR": "teal-9-horse",
            "STAGE": "production-eu",
            "DB_PASSWORD": "hunter2hunter2",
        }
    },
    "KMSKeyArn": "arn:aws:kms:eu-west-1:123456789012:key/abcd",
}


def test_a_lambda_environment_keeps_its_names_and_loses_every_value():
    clean = sanitize(_pretty(FUNCTION))
    for value in ("teal-9-horse", "production-eu", "hunter2hunter2"):
        assert value not in clean
    shown = json.loads(clean)
    assert shown["Environment"]["Variables"] == {
        "FAVOURITE_COLOUR": MARK,
        "STAGE": MARK,
        "DB_PASSWORD": MARK,
    }
    # Everything else is as it was.
    assert {k: v for k, v in shown.items() if k != "Environment"} == {
        k: v for k, v in FUNCTION.items() if k != "Environment"
    }


def test_output_with_nothing_to_hide_comes_back_untouched():
    """Not re-written, so not even its spacing changes."""
    text = '{"Reservations": [ {"Instances": [{"InstanceId": "i-0abc", "KeyName": "ops"}]} ]}'
    assert sanitize(text) == text
    assert sanitize("") == "" and sanitize("no secrets here [] {}") == "no secrets here [] {}"


def test_the_details_pane_is_text_around_json_and_both_are_read():
    pane = (
        "Runtime                python3.12\n"
        "Environment variables  FAVOURITE_COLOUR, STAGE\n\n"
        "── Full output ──\n" + _pretty(FUNCTION)
    )
    clean = sanitize(pane)
    assert "teal-9-horse" not in clean and "hunter2hunter2" not in clean
    assert clean.startswith("Runtime                python3.12\nEnvironment variables")
    assert '"FAVOURITE_COLOUR": "[REDACTED]"' in clean  # still laid out as it was
    assert '\n  "FunctionName": "api-handler"' in clean


@pytest.mark.parametrize(
    "document, secret, kept",
    [
        (
            {"containerDefinitions": [{"environment": [{"name": "MODE", "value": "fast-lane"}]}]},
            "fast-lane",
            "MODE",
        ),
        (
            {
                "environment": {
                    "image": "aws/codebuild/standard:7.0",
                    "environmentVariables": [
                        {"name": "NPM_TOKEN", "value": "npm-abc-123", "type": "PLAINTEXT"}
                    ],
                }
            },
            "npm-abc-123",
            "aws/codebuild/standard:7.0",
        ),
        (
            {"SourceConfiguration": {"RuntimeEnvironmentVariables": {"REGION_NAME": "moon-base"}}},
            "moon-base",
            "REGION_NAME",
        ),
        (
            {"stageVariables": {"upstream": "internal-only-host"}},
            "internal-only-host",
            "upstream",
        ),
        (
            {
                "OptionSettings": [
                    {
                        "Namespace": "aws:elasticbeanstalk:application:environment",
                        "OptionName": "PLAN",
                        "Value": "gold-tier",
                    }
                ]
            },
            "gold-tier",
            "PLAN",
        ),
    ],
    ids=["ecs", "codebuild", "apprunner", "api-gateway-stage", "elastic-beanstalk"],
)
def test_environment_variables_of_the_other_services(document, secret, kept):
    clean = sanitize(json.dumps(document))
    assert secret not in clean and kept in clean


def test_what_an_ecs_secret_points_at_is_not_the_secret():
    task = {"secrets": [{"name": "DB_PASS", "valueFrom": "arn:aws:ssm:eu-west-1:1:parameter/db"}]}
    assert sanitize(json.dumps(task)) == json.dumps(task)


@pytest.mark.parametrize(
    "command",
    [
        "lambda get-function-configuration --function-name f --query Environment.Variables",
        "lambda list-functions --query Functions[].Environment.Variables",
        "lambda get-function-configuration --function-name f --query=Environment",
        "ecs describe-task-definition --task-definition t "
        "--query taskDefinition.containerDefinitions[].environment",
    ],
    ids=["one-function", "every-function", "equals-form", "ecs"],
)
def test_values_asked_for_by_themselves_are_known_by_the_question(command):
    """``--query`` strips the structure that says a value is an environment value."""
    argv = aws_cli.split_command(command)
    assert "teal-9-horse" not in sanitize('{"FAVOURITE_COLOUR": "teal-9-horse"}', argv)
    assert "teal-9-horse" not in sanitize('[[{"name": "C", "value": "teal-9-horse"}]]', argv)
    assert sanitize("teal-9-horse\n", argv).strip() == MARK  # --output text
    assert '"FAVOURITE_COLOUR"' in sanitize('{"FAVOURITE_COLOUR": "teal-9-horse"}', argv)


def test_a_query_for_something_else_is_left_alone():
    argv = aws_cli.split_command("lambda list-functions --query Functions[].FunctionName")
    assert sanitize('["api-handler", "worker"]', argv) == '["api-handler", "worker"]'


# ── Headers and tokens ───────────────────────────────────────────────


def test_authorization_headers_in_a_lambda_response():
    response = {
        "statusCode": 200,
        "headers": {
            "Authorization": "Bearer dummy-token-not-real-1234",
            "Set-Cookie": "session=abc123; HttpOnly",
            "x-api-key": "k-000111222",
            "Content-Type": "application/json",
        },
        "multiValueHeaders": {"cookie": ["a=1", "b=2"]},
        "body": json.dumps({"access_token": "tok-999", "user": "sam"}),
    }
    clean = sanitize("Response:\n" + _pretty(response))
    for secret in ("dummy-token-not-real-1234", "abc123", "k-000111222", "a=1", "b=2", "tok-999"):
        assert secret not in clean
    shown = json.loads(clean.removeprefix("Response:\n"))
    assert shown["statusCode"] == 200
    assert shown["headers"]["Content-Type"] == "application/json"
    # JSON inside a string is read as JSON, and stays JSON.
    assert json.loads(shown["body"]) == {"access_token": MARK, "user": "sam"}


@pytest.mark.parametrize(
    "line, secret",
    [
        ("INFO calling upstream Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
        ("INFO Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        ("DEBUG headers={'authorization': 'Token 0123456789'}", "0123456789"),
        ("retrying with bearer eyJhbGciOiJIUzI1NiJ9.e30.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("request cookie: sid=s3ss10n; theme=dark", "s3ss10n"),
        ("GET https://b.s3.amazonaws.com/k?X-Amz-Signature=0a1b2c3d&X-Amz-Expires=60", "0a1b2c3d"),
    ],
    ids=["bearer", "basic", "quoted", "no-header", "cookie", "presigned-url"],
)
def test_tokens_in_log_lines(line, secret):
    clean = sanitize(line)
    assert secret not in clean and MARK in clean
    assert clean.split()[0] == line.split()[0]  # the line is still the line


def test_headers_given_as_name_and_value():
    origin = {
        "CustomHeaders": {
            "Items": [
                {"HeaderName": "X-Origin-Secret", "HeaderValue": "edge-shared-value"},
                {"HeaderName": "X-Trace", "HeaderValue": "on"},
            ]
        }
    }
    clean = json.loads(sanitize(json.dumps(origin)))
    assert clean["CustomHeaders"]["Items"][0]["HeaderValue"] == MARK
    assert clean["CustomHeaders"]["Items"][1]["HeaderValue"] == "on"


# ── CloudFormation and other named values ────────────────────────────


def test_a_stack_output_is_judged_by_what_it_is_called():
    stack = {
        "Stacks": [
            {
                "StackName": "orders",
                "Outputs": [
                    {"OutputKey": "DbPassword", "OutputValue": "correct-horse"},
                    {"OutputKey": "ApiUrl", "OutputValue": "https://api.example.com"},
                    {"OutputKey": "DatabaseUrl", "OutputValue": "db.internal:5432/orders"},
                ],
                "Parameters": [
                    {"ParameterKey": "SlackToken", "ParameterValue": "xapp-made-up"},
                    {"ParameterKey": "InstanceType", "ParameterValue": "t3.micro"},
                ],
                "Tags": [{"Key": "Name", "Value": "orders"}],
            }
        ]
    }
    clean = json.loads(sanitize(_pretty(stack)))["Stacks"][0]
    assert [o["OutputValue"] for o in clean["Outputs"]] == [MARK, "https://api.example.com", MARK]
    assert [p["ParameterValue"] for p in clean["Parameters"]] == [MARK, "t3.micro"]
    assert clean["Tags"] == [{"Key": "Name", "Value": "orders"}]
    assert clean["StackName"] == "orders"


def test_exports_secure_parameters_and_secrets_manager():
    assert "v-1" not in sanitize('{"Exports": [{"Name": "shared-api-key", "Value": "v-1"}]}')
    secure = {"Parameter": {"Name": "/prod/plan", "Type": "SecureString", "Value": "gold"}}
    assert json.loads(sanitize(json.dumps(secure)))["Parameter"]["Value"] == MARK
    secret = {"Name": "prod/db", "SecretString": '{"username": "app", "pw": "x1"}', "ARN": "arn:x"}
    clean = json.loads(sanitize(json.dumps(secret)))
    assert clean == {"Name": "prod/db", "SecretString": MARK, "ARN": "arn:x"}


@pytest.mark.parametrize(
    "name",
    [
        "ClientSecret",
        "SecretAccessKey",
        "SessionToken",
        "authorizationToken",
        "MasterUserPassword",
        "X-Api-Key",
        "id_token",
        "AccountPassword",
        "KeyMaterial",
        "ConnectionString",
        "DATABASE_URL",
    ],
)
def test_names_that_hold_a_secret(name):
    assert is_secret_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "NextToken",  # the model needs it to ask for the next page
        "nextContinuationToken",
        "clientToken",
        "uploadSequenceToken",
        "SecretArn",
        "SecretsManagerSecretId",
        "PasswordLastUsed",
        "PasswordResetRequired",
        "RefreshTokenValidity",
        "HttpTokens",
        "max_tokens",
        "authorizationType",
        "apiKeySource",
        "KeyName",
        "AccessKeyId",
        "KmsKeyId",
        "MasterUsername",
    ],
)
def test_names_that_are_only_about_one(name):
    assert not is_secret_name(name)


def test_identifiers_the_model_needs_survive():
    described = {
        "NextToken": "eyJuZXh0IjogIjIwMCJ9",
        "MasterUserSecret": {
            "SecretArn": "arn:aws:secretsmanager:eu-west-1:123456789012:secret:rds!db-1",
            "SecretStatus": "active",
        },
        "MetadataOptions": {"HttpTokens": "required"},
        "repositoryCredentials": {"credentialsParameter": "arn:aws:secretsmanager:x:1:secret:r"},
        "PendingModifiedValues": {"MasterUserPassword": "****"},
    }
    assert sanitize(_pretty(described)) == _pretty(described)


# ── Logs and connection strings ──────────────────────────────────────


@pytest.mark.parametrize(
    "line, secret, kept",
    [
        ("INFO db password=hunter2 host=db1", "hunter2", "host=db1"),
        ("config: db_password: 'two words' retries: 3", "two words", "retries: 3"),
        ('WARN {"level":"warn","client_secret":"zz-9","n":1}', "zz-9", '"n":1'),
        ("Server=db;User Id=sa;Password=p4ss!;Database=orders", "p4ss!", "Database=orders"),
        ("jdbc:postgresql://db/orders?user=app&password=pg-pw&ssl=true", "pg-pw", "ssl=true"),
        ("connecting to postgres://app:pg-pw@db.internal:5432/orders", "pg-pw", "db.internal"),
        ("cache at redis://:r3dis-pw@cache.internal:6379/0", "r3dis-pw", "cache.internal"),
        ("mongodb+srv://svc:m0ngo@cluster0.example.net/app", "m0ngo", "cluster0.example.net"),
        (
            "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
            "wJalrXUtn",
            "export",
        ),
    ],
    ids=[
        "key=value",
        "quoted",
        "json-in-a-line",
        "ado",
        "jdbc",
        "url-login",
        "redis-no-user",
        "mongodb",
        "aws-secret-key",
    ],
)
def test_credentials_in_logs_and_connection_strings(line, secret, kept):
    clean = sanitize(line)
    assert secret not in clean
    assert kept in clean


@pytest.mark.parametrize(
    "line",
    [
        "INFO max_tokens=4096 temperature=0.2",
        "PWD=/var/task",
        "secret arn:aws:secretsmanager:eu-west-1:123456789012:secret:prod/db-AbCdEf rotated",
        "password_reset_required: true",
        "listening on https://example.com:8443/path",
        "[INFO] 12 rows in 0.3s (cache: hit)",
    ],
    ids=["a-count", "working-directory", "an-arn", "a-flag", "a-port", "ordinary"],
)
def test_ordinary_log_lines_are_not_mangled(line):
    assert sanitize(line) == line


def test_a_private_key_goes_to_its_end_not_just_its_first_line():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nAAAAB3\n-----END RSA PRIVATE KEY-----"
    clean = sanitize(f"before\n{pem}\nafter")
    assert "MIIEow" not in clean and "AAAAB3" not in clean
    assert clean.startswith("before\n") and clean.endswith("\nafter")
    # As ``ec2 create-key-pair`` returns it: escaped, in a JSON string.
    created = sanitize(json.dumps({"KeyName": "ops", "KeyMaterial": pem}))
    assert "MIIEow" not in created and '"KeyName": "ops"' in created
    assert "MIIEow" not in sanitize("-----BEGIN PRIVATE KEY-----\nMIIEow")  # cut short


def test_a_piece_of_a_document_that_was_cut_short_still_says_what_it_is():
    whole = _pretty({"Functions": [FUNCTION, dict(FUNCTION, FunctionName="second")]})
    cut = whole[: whole.rindex('"Variables"') + 60]  # the second function is half there
    clean = sanitize(cut)
    first = clean[: clean.index("second")]
    assert "teal-9-horse" not in first and "hunter2hunter2" not in first
    # ...and pieces that start at the values themselves: the key they
    # were the value of is all that says what they are.
    for piece in (
        '"Variables": {"FAVOURITE_COLOUR": "teal-9-horse"}, "x": ',
        '    "environment": [\n {"name": "C", "value": "teal-9-horse"}\n ],\n "x": ',
        'r", "SecretString": ["teal-9-horse"], "x": ',
    ):
        assert "teal-9-horse" not in sanitize(piece), piece
    assert sanitize('"Tags": {"colour": "teal-9-horse"}, "x": ').count("teal-9-horse") == 1


def test_text_full_of_brackets_does_not_stall():
    """Every ``[`` might open JSON, and finding out that it doesn't can be slow.

    Each of these fails a thousand levels down. Unbounded, this took
    most of a minute; the search for JSON gives up long before.
    """
    import time

    began = time.monotonic()
    clean = sanitize('["x", ' * 50_000 + " password=hunter2")
    assert time.monotonic() - began < 10
    assert "hunter2" not in clean  # the rest is still read as text


def test_deeply_nested_json_is_withheld_rather_than_crashing():
    deep = "[" * 100_000 + "]" * 100_000
    assert isinstance(sanitize(deep), str)


def test_json_too_deep_to_read_is_not_passed_on_unread(monkeypatch):
    def too_deep(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(aws_redact, "_walk", too_deep)
    text = 'before {"Variables": {"FAVOURITE_COLOUR": "teal-9-horse"}} after'
    assert sanitize(text) == f"before {MARK} after"


# ── The AI's own AWS commands ────────────────────────────────────────


def _run_tool(monkeypatch, tool, args, output, code=0):
    monkeypatch.setattr(aws_cli, "run", lambda argv, **kw: (output, code))
    return asyncio.run(tool(args))


def test_the_aws_tool_withholds_and_says_so(monkeypatch):
    from polyglot_ai.core.ai.tools.aws_tools import aws_cli_tool

    out = _run_tool(
        monkeypatch,
        aws_cli_tool,
        {"command": "lambda get-function-configuration --function-name api-handler"},
        _pretty(FUNCTION),
    )
    assert "teal-9-horse" not in out and "hunter2hunter2" not in out
    assert '"FunctionName": "api-handler"' in out
    assert out.endswith(aws_redact.NOTE)  # so the model doesn't report "[REDACTED]" as a value

    plain = _run_tool(
        monkeypatch, aws_cli_tool, {"command": "ec2 describe-instances"}, '{"Reservations": []}'
    )
    assert plain == '{"Reservations": []}'


def test_the_aws_tool_knows_what_was_asked_for(monkeypatch):
    """``--query`` for the environment returns the values with nothing around them."""
    from polyglot_ai.core.ai.tools.aws_tools import aws_cli_tool

    out = _run_tool(
        monkeypatch,
        aws_cli_tool,
        {"command": "lambda get-function-configuration --function-name f --query Environment"},
        '{"FAVOURITE_COLOUR": "teal-9-horse"}',
    )
    assert "teal-9-horse" not in out and "FAVOURITE_COLOUR" in out


def test_the_aws_tool_withholds_before_it_cuts_to_size(monkeypatch):
    """Cut first, the secret sat in half a document that could not be read as one."""
    from polyglot_ai.core.ai.tools import aws_tools

    def listing(padding: int) -> str:
        first = {"FunctionName": "first", "Description": "x" * padding}
        return _pretty({"Functions": [first, FUNCTION, dict(FUNCTION, FunctionName="last")]})

    # The size limit falls in the middle of the function's environment.
    text = listing(aws_tools._MAX_OUTPUT - listing(0).index('"STAGE"'))
    assert text.index("teal-9-horse") < aws_tools._MAX_OUTPUT < text.index("hunter2hunter2")

    out = _run_tool(monkeypatch, aws_tools.aws_cli_tool, {"command": "lambda list-functions"}, text)
    assert "teal-9-horse" not in out and "hunter2hunter2" not in out
    assert "more characters)" in out and out.endswith(aws_redact.NOTE)


def test_the_log_tool_withholds_what_the_application_logged(monkeypatch):
    from polyglot_ai.core.ai.tools.aws_tools import aws_logs_tail

    out = _run_tool(
        monkeypatch,
        aws_logs_tail,
        {"log_group": "/aws/lambda/api-handler"},
        "2026-12-01T10:00:00 START\n"
        "2026-12-01T10:00:01 calling billing with Authorization: Bearer dummy-token-1234\n"
        "2026-12-01T10:00:02 db password=hunter2hunter2\n"
        "2026-12-01T10:00:03 END",
    )
    assert "dummy-token-1234" not in out and "hunter2hunter2" not in out
    assert "2026-12-01T10:00:03 END" in out


def test_the_registry_passes_the_withheld_answer_on(monkeypatch, tmp_path):
    """End to end, the way the chat calls it."""
    from polyglot_ai.core.ai.tools import ToolRegistry
    from polyglot_ai.core.sandbox import Sandbox

    monkeypatch.setattr(aws_cli, "run", lambda argv, **kw: (_pretty(FUNCTION), 0))
    registry = ToolRegistry(Sandbox(tmp_path), None)
    out = asyncio.run(
        registry.execute("aws_cli", '{"command": "lambda get-function-configuration"}')
    )
    assert "teal-9-horse" not in out and "FAVOURITE_COLOUR" in out


def test_the_same_command_through_the_shell_says_no_more(monkeypatch):
    from polyglot_ai.core.ai.tools import shell_tools

    assert shell_tools._aws_command("AWS_PROFILE=work aws lambda list-functions") == [
        "lambda",
        "list-functions",
    ]
    assert shell_tools._aws_command("/usr/local/bin/aws s3 ls | head") == ["s3", "ls", "|", "head"]
    assert shell_tools._aws_command("ls -la") is None

    class _Sandbox:
        async def exec_command(self, command, workdir, **kw):
            return _pretty(FUNCTION), 0

    out = asyncio.run(
        shell_tools.shell_exec(
            _Sandbox(), {"command": "aws lambda get-function-configuration --function-name f"}
        )
    )
    assert "teal-9-horse" not in out and "hunter2hunter2" not in out
    assert "FAVOURITE_COLOUR" in out


@pytest.mark.parametrize("name", ["KEY", "NAME", "Key", "name"])
def test_environment_map_has_no_reserved_names(name):
    variables = {name: "sample-sensitive", "value": "another-value"}
    clean = json.loads(sanitize(json.dumps({"Environment": {"Variables": variables}})))
    assert clean["Environment"]["Variables"] == {name: MARK, "value": MARK}
    argv = ["lambda", "get-function-configuration", "--query", "Environment.Variables"]
    assert json.loads(sanitize(json.dumps(variables), argv)) == {name: MARK, "value": MARK}


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("lambda get-function-configuration --output text", "VARIABLES\tsample-sensitive"),
        ("lambda list-functions --output=yaml", "Variables:\n  X: sample-sensitive"),
        ("lambda get-function-configuration", "VARIABLES\tsample-sensitive"),
        (
            "cloudformation describe-stacks --query 'Stacks[].Outputs[].OutputValue'",
            '["sample-sensitive"]',
        ),
        ("cloudformation list-exports --query=Exports[].Value", '["sample-sensitive"]'),
        ("ssm get-parameter --query Parameter.Value", '"sample-sensitive"'),
        (
            "lambda list-functions --query 'Functions[].Environment.Variables.KEY'",
            '"sample-sensitive"',
        ),
    ],
)
def test_ambiguous_output_is_withheld_by_both_tools(monkeypatch, command, output):
    from polyglot_ai.core.ai.tools import aws_tools, shell_tools

    class Sandbox:
        async def exec_command(self, *args, **kwargs):
            return output, 0

    direct = _run_tool(monkeypatch, aws_tools.aws_cli_tool, {"command": command}, output)
    shell = asyncio.run(shell_tools.shell_exec(Sandbox(), {"command": "aws " + command}))
    for result in (direct, shell):
        assert MARK in result and "sample-sensitive" not in result


def test_service_name_as_log_group_does_not_hide_logs():
    assert sanitize("healthy", ["logs", "tail", "lambda"]) == "healthy"


def test_shell_pipeline_without_spaces_withholds_projected_values():
    from polyglot_ai.core.ai.tools import shell_tools

    words = shell_tools._aws_command(
        "aws.exe lambda list-functions|jq '.Functions[].Environment.Variables'"
    )
    assert sanitize('{"KEY":"sample-sensitive"}', words) == MARK
