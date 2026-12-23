"""The app side of the 3F wiring: two base URLs, and Application Insights that never sees an approval token."""

import os

import pytest

from app import telemetry
from app.config import Settings, settings
from app.models import Ticket
from app.teams import new_ticket_card
from app.telemetry import EXCLUDED_URLS, start_telemetry

EXCLUSION_VARIABLES = ("OTEL_PYTHON_EXCLUDED_URLS", "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in EXCLUSION_VARIABLES:
        monkeypatch.delenv(name, raising=False)


# ---- Two addresses -----------------------------------------------------------------


def test_a_ticket_link_uses_the_web_address_when_there_is_one():
    both = Settings(public_base_url="https://respond.example.org", web_base_url="https://tickets.example.org")
    assert both.ticket_link_base == "https://tickets.example.org"


def test_one_address_still_serves_both_in_development():
    assert Settings(public_base_url="http://localhost:8000").ticket_link_base == "http://localhost:8000"
    assert Settings().ticket_link_base == ""


def test_a_teams_card_opens_the_ticket_on_the_web_app_not_the_public_one(db_session, monkeypatch):
    ticket = Ticket(subject="Printer", requester_email="me@example.com")
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)
    monkeypatch.setattr(settings, "public_base_url", "https://respond.example.org")
    monkeypatch.setattr(settings, "web_base_url", "https://tickets.example.org/")

    [action] = new_ticket_card(ticket)["attachments"][0]["content"]["actions"]

    assert action["url"] == f"https://tickets.example.org/tickets/{ticket.number}"


# ---- Application Insights ------------------------------------------------------------


def test_nothing_starts_without_a_connection_string(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "")
    calls = []

    assert start_telemetry(lambda **kwargs: calls.append(kwargs)) is False

    assert calls == []


def test_it_starts_with_the_connection_string_and_skips_approval_links(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")
    calls = []

    assert start_telemetry(lambda **kwargs: calls.append(kwargs)) is True

    # No sampling_ratio at the default 1.0: the distro keeps its own default sampler (see start_telemetry).
    assert calls == [{"connection_string": "InstrumentationKey=abc"}]
    import os

    for name in EXCLUSION_VARIABLES:
        assert "/approvals/" in os.environ[name].split(",")


def test_the_exclusion_is_set_before_the_instrumentation_starts(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")
    import os

    seen = {}

    def configure(**kwargs):
        seen.update({name: os.environ.get(name) for name in EXCLUSION_VARIABLES})

    start_telemetry(configure)

    assert all("/approvals/" in (value or "") for value in seen.values())


def test_existing_exclusions_are_kept_and_not_duplicated(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")
    monkeypatch.setenv("OTEL_PYTHON_EXCLUDED_URLS", "/health")
    import os

    start_telemetry(lambda **kwargs: None)
    start_telemetry(lambda **kwargs: None)

    assert os.environ["OTEL_PYTHON_EXCLUDED_URLS"].split(",") == ["/health", *EXCLUDED_URLS]


def test_a_telemetry_failure_does_not_stop_the_app(monkeypatch, caplog):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")

    def broken(**kwargs):
        raise RuntimeError("no network")

    assert start_telemetry(broken) is False
    assert "carrying on without telemetry" in caplog.text


def test_the_real_package_is_importable():
    # The default `configure` imports it; a typo in the name would only show on staging otherwise.
    from azure.monitor.opentelemetry import configure_azure_monitor

    assert callable(configure_azure_monitor)
    assert telemetry.EXCLUDED_URLS == ("/approvals/", "/feedback/", "/reopen/")


# ---- Azure SDK HTTP logging and the sampling ratio (#367) ----------------------------


@pytest.fixture
def root_at_info(monkeypatch):
    """The worker's root logger level, with the Azure and httpx loggers back to inheriting it."""
    import logging

    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    names = ("azure", "azure.core.pipeline.policies.http_logging_policy", "httpx")
    saved = {name: logging.getLogger(name).level for name in names}
    for name in names:
        logging.getLogger(name).setLevel(logging.NOTSET)
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def _assert_http_loggers_quiet_and_app_loud():
    import logging

    assert logging.getLogger("azure").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("azure.core.pipeline.policies.http_logging_policy").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("app.worker").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("uvicorn.access").level == logging.NOTSET  # not lowered here


def test_quieting_the_http_loggers_leaves_the_apps_own_loggers_at_info(root_at_info):
    import logging

    assert logging.getLogger("azure.core.pipeline.policies.http_logging_policy").getEffectiveLevel() == logging.INFO
    telemetry.quiet_http_client_logging()
    _assert_http_loggers_quiet_and_app_loud()


def test_the_worker_start_up_quiets_the_http_loggers(root_at_info, monkeypatch):
    from app import worker

    monkeypatch.setattr(worker, "unsafe_setting_errors", lambda config: ["stop here"])  # returns 2 before any scheduler
    assert worker.main() == 2
    _assert_http_loggers_quiet_and_app_loud()


def test_the_web_app_start_up_quiets_the_http_loggers():
    # A fresh interpreter imports app.main the way uvicorn does; reloading it here would rebuild the app
    # other tests hold and run the start-up calls twice in this process.
    import subprocess
    import sys

    code = (
        "import logging; logging.getLogger().setLevel(logging.INFO); import app.main; "
        "assert logging.getLogger('azure.core.pipeline.policies.http_logging_policy').getEffectiveLevel() == logging.WARNING; "
        "assert logging.getLogger('azure').getEffectiveLevel() == logging.WARNING; "
        "assert logging.getLogger('app.main').getEffectiveLevel() == logging.INFO"
    )
    env = {**os.environ, "ENV": "dev", "APP_ROLE": "web"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_configured_sampling_ratio_is_passed_on(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")
    monkeypatch.setattr(settings, "applicationinsights_sampling_ratio", 0.25)
    calls = []

    start_telemetry(lambda **kwargs: calls.append(kwargs))

    assert calls[0]["sampling_ratio"] == 0.25


def test_the_default_ratio_leaves_the_distros_own_sampler_alone(monkeypatch):
    monkeypatch.setattr(settings, "applicationinsights_connection_string", "InstrumentationKey=abc")
    monkeypatch.setattr(settings, "applicationinsights_sampling_ratio", 1.0)
    calls = []

    start_telemetry(lambda **kwargs: calls.append(kwargs))

    assert "sampling_ratio" not in calls[0]


def test_the_sampling_ratio_defaults_to_keeping_everything():
    assert Settings().applicationinsights_sampling_ratio == 1.0


@pytest.mark.parametrize("ratio", [0, -1, 1.5])
def test_an_out_of_range_sampling_ratio_is_refused_at_start_up(ratio):
    from app.config import unsafe_setting_errors

    errors = unsafe_setting_errors(Settings(env="dev", applicationinsights_sampling_ratio=ratio))
    assert any("APPLICATIONINSIGHTS_SAMPLING_RATIO" in e for e in errors)


@pytest.mark.parametrize("ratio", [0.25, 1, 1.0])
def test_an_in_range_sampling_ratio_is_accepted(ratio):
    from app.config import unsafe_setting_errors

    errors = unsafe_setting_errors(Settings(env="dev", applicationinsights_sampling_ratio=ratio))
    assert not any("APPLICATIONINSIGHTS_SAMPLING_RATIO" in e for e in errors)
