import time

import pytest

from ai_taskyard import redact as redact_module
from ai_taskyard.redact import REDACTED, find_secrets, printable, redact, secret_env, short_lines

# Built from pieces so this file doesn't look like it holds real secrets.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GITHUB = "ghp_" + "a" * 36
SLACK = "xoxb-" + "1234567890-abcdef"
API = "sk-" + "proj-" + "A1b2C3d4E5f6G7h8I9j0K"
GOOGLE = "AIza" + "B" * 35
JWT = "eyJ" + "hbGciOiJIUzI1" + ".eyJ" + "zdWIiOiIxMjM0" + ".abcdefghijkl"
KEY_BLOCK = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEow\nAAAA\n-----END RSA " + "PRIVATE KEY-----"


@pytest.mark.parametrize(
    "text, kind",
    [
        (f"key = {AWS}", "AWS access key"),
        (f"token: {GITHUB}", "GitHub token"),
        (SLACK, "Slack token"),
        (f"OPENAI={API}", "API key (sk-...)"),
        (GOOGLE, "Google API key"),
        (f"Authorization: Bearer {JWT}", "JSON web token"),
        (KEY_BLOCK, "private key"),
        ('password = "hunter2hunter2"', "password or token in quotes"),
        ("'api_key': 'abcdefgh12345'", "password or token in quotes"),
        # A name with a prefix, and NAME=value with no quotes (security audit F-25).
        ('DB_PASSWORD = "dummyvalue1234"', "password or token in quotes"),
        ('AWS_SECRET_ACCESS_KEY="dummyvalue1234abcd"', "password or token in quotes"),
        ('stripe_api_key = "dummyvalue1234"', "password or token in quotes"),
        ("AI_TASKYARD_IMAP_PASSWORD=dummyvalue1234", "password or token after ="),
        ("export API_KEY=abcdefgh1234", "password or token after ="),
        ("password=dummyvalue1234", "password or token after ="),
        ("log\ndb-token=dummyvalue1234\nmore", "password or token after ="),
        ("tool --password=dummyvalue1234 --verbose", "password or token after ="),
        ("https://example.com/hook?token=dummyvalue1234&a=1", "password or token after ="),
    ],
)
def test_finds_secrets(text, kind):
    assert kind in find_secrets(text)


@pytest.mark.parametrize(
    "text",
    [
        'password = os.environ["DB_PASSWORD"]',  # read from the environment: fine
        'token = "${TOKEN}"',  # a placeholder
        'password = "<your password>"',
        'secret = "short"',  # too short to be a real one
        "The worker fixed the password reset page.",
        "sk-learn is a library",
        # Code passing a value on, not a secret written out.
        "connect(password=password)",
        "client(token=s3_token_value)",
        "f(\n    password=secret_value123,\n)",
        "password = get_password()",
        "TOKEN=$(cat token.txt)",
        "PASSWORD=${DB_PASSWORD}",
        "SECRET_FILE=/run/secrets/db",
        "PWD=/home/someone/project",  # the current folder, not a password
    ],
)
def test_leaves_ordinary_text_alone(text):
    assert find_secrets(text) == []
    assert redact(text) == text


def test_redact_hides_the_value_but_keeps_the_label():
    assert redact('password = "hunter2hunter2"') == f'password = "{REDACTED}"'
    assert redact(f"export KEY={AWS} # prod") == f"export KEY={REDACTED} # prod"


def test_redact_hides_a_whole_private_key():
    text = f"before\n{KEY_BLOCK}\nafter"
    assert redact(text) == f"before\n{REDACTED}\nafter"


def test_redact_hides_a_cut_off_private_key_to_the_end():
    text = "log line\n-----BEGIN " + "PRIVATE KEY-----\nMIIEow\nAAAA"
    assert redact(text) == f"log line\n{REDACTED}"


def test_each_kind_is_named_once():
    assert find_secrets(f"{AWS} and {AWS}") == ["AWS access key"]


def test_printable_removes_terminal_codes_and_control_characters():
    coloured = "\x1b[31merror:\x1b[0m bad\r\n"
    assert printable(coloured) == "error: bad\n"
    title = "\x1b]0;new window title\x07done"
    assert printable(title) == "done"
    assert printable("1 | " + "\x00" * 50 + "x") == "1 | x"  # a damaged file echoed by a tool
    assert printable("tab\tand ünïcode\nkept") == "tab\tand ünïcode\nkept"
    assert printable("spinner\rdone") == "spinnerdone"


def test_short_lines_cuts_long_lines_only():
    text = "short\n" + "x" * 500 + "\n" + "  |" + " " * 400 + "^"
    assert short_lines(text, longest=10).splitlines() == ["short", "xxxxxxxxxx ...", "  | ..."]


def test_redact_hides_prefixed_and_unquoted_values_but_keeps_the_name():
    assert redact('DB_PASSWORD = "dummyvalue1234"') == f'DB_PASSWORD = "{REDACTED}"'
    assert redact("AI_TASKYARD_IMAP_PASSWORD=dummyvalue1234 next") == (
        f"AI_TASKYARD_IMAP_PASSWORD={REDACTED} next"
    )
    assert redact("x\npassword=hunter2hunter2\ny") == f"x\npassword={REDACTED}\ny"


def test_values_of_secret_environment_variables_are_hidden(monkeypatch):
    """Security audit F-25: the mailbox password and required_env values AI Taskyard knows."""
    monkeypatch.setattr(redact_module, "_SECRET_ENV", set())
    monkeypatch.setenv("SOME_APP_KEY", "plainvalue-without-a-label")
    monkeypatch.setenv("SHORT_ONE", "abc")
    text = "the tool printed plainvalue-without-a-label and abc"
    assert find_secrets(text) == []
    secret_env("some_app_key", "SHORT_ONE")
    assert find_secrets(text) == ["the value of a secret environment variable"]
    assert redact(text) == f"the tool printed {REDACTED} and abc"  # too short to hide


def test_project_required_env_values_are_secret(tmp_path, monkeypatch):
    from ai_taskyard.config import load_config

    monkeypatch.setattr(redact_module, "_SECRET_ENV", set())
    monkeypatch.setenv("APP_DEPLOY_KEY", "value-of-the-deploy-key")
    (tmp_path / "config.toml").write_text(
        '[projects.app]\npath = "/x"\nrequired_env = ["APP_DEPLOY_KEY"]\n', encoding="utf-8"
    )
    load_config(tmp_path)
    assert redact("key: value-of-the-deploy-key") == f"key: {REDACTED}"


def test_the_filter_takes_linear_time():
    """Security audit F-24: a long run of 'eyJ-' used to take time growing with its square."""
    started = time.process_time()
    assert find_secrets("eyJ-" * 250_000) == []
    redact("eyJ-" * 250_000)
    find_secrets("a_" * 500_000 + "=")
    find_secrets("A_" * 500_000 + "=x")
    find_secrets("--a-" * 250_000)
    assert time.process_time() - started < 10  # quadratic took many minutes
    assert find_secrets(f"x-{JWT}") == []  # a token starts a run of token characters
    assert find_secrets(f"Bearer {JWT}") == ["JSON web token"]
