"""Tests for liaise.notify: silent no-op when unconfigured, never raises; bodies carry no case text."""

from __future__ import annotations

import json

import pytest
from notices.channels.recording import RecordingChannel

from liaise.notify import (
    NOTICE_DAILY_CAP,
    NOTICE_DEPLOY_FAILED,
    NOTICE_ERROR,
    NOTICE_EVENTS,
    NOTICE_NO_CHANNEL,
    NOTICE_RUN_LOST,
    NOTICE_TITLES,
    notice_body,
    notice_title,
    notify,
    under_test,
    ALLOW_UNDER_TEST_ENV,
    ntfy_channel,
    UNDER_TEST_ENV,
)


def test_a_notice_body_names_the_subject_cases_event_and_cause_and_points_at_case_show():
    body = notice_body(
        NOTICE_DEPLOY_FAILED, subject="example-app", case_ids=["example-app-1", "example-app-2"], cause="exit code 2"
    )
    assert body.splitlines() == [
        "subject: example-app",
        "case: example-app-1, example-app-2",
        f"event: {NOTICE_DEPLOY_FAILED}",
        "cause: exit code 2",
        "see liaise case show example-app-1",
        "see liaise case show example-app-2",
    ]


def test_a_notice_body_without_a_case_or_cause_points_at_the_status():
    assert notice_body(NOTICE_RUN_LOST, subject="example-app").splitlines() == [
        "subject: example-app",
        f"event: {NOTICE_RUN_LOST}",
        "see liaise status",
    ]


def test_a_notice_body_refuses_an_event_it_does_not_know():
    """The events are a closed vocabulary: a free-text event could carry what a case holds."""
    assert "the partner's message" not in NOTICE_EVENTS
    with pytest.raises(ValueError, match="notice event"):
        notice_body("the partner's message", subject="example-app")


def test_every_event_has_a_title_of_fixed_text_and_the_case_ids():
    """S9 #2: a title goes out with the body, and is built from nothing a case holds."""
    assert set(NOTICE_TITLES) == set(NOTICE_EVENTS)
    for event in NOTICE_EVENTS:
        title = notice_title(event, subject="example-app", case_ids=["example-app-1"], cause="crashed")
        assert "example-app" in title


def test_a_title_names_a_cause_only_for_an_error_and_only_as_its_class():
    kept_out = "exit code 2"
    deploy = notice_title(NOTICE_DEPLOY_FAILED, subject="example-app", case_ids=["example-app-1"], cause=kept_out)
    assert deploy == "liaise: example-app-1 landed but did not deploy"
    error = notice_title(NOTICE_ERROR, subject="example-app", case_ids=["example-app-1"], cause="timed_out")
    assert error == "liaise: example-app-1 timed_out"
    with pytest.raises(ValueError, match="error class"):
        notice_title(NOTICE_ERROR, subject="example-app", case_ids=["example-app-1"], cause="the partner's message")


def test_a_title_names_the_case_not_its_reporter_and_the_subject_without_a_case():
    no_channel = notice_title(NOTICE_NO_CHANNEL, subject="example-app", case_ids=["example-app-1"])
    assert no_channel == "no channel to reach the reporter of example-app-1"
    assert notice_title(NOTICE_DAILY_CAP, subject="example-app") == "liaise: example-app reached its daily cap"
    with pytest.raises(ValueError, match="notice event"):
        notice_title("the partner's message", subject="example-app")


def test_notify_noops_when_topic_env_unset(monkeypatch):
    monkeypatch.delenv("LIAISE_TEST_TOPIC", raising=False)
    channel = RecordingChannel("rec")
    assert notify("title", "body", topic_env="LIAISE_TEST_TOPIC", channel=channel) is False
    assert channel.outbox == []


def test_notify_reaches_the_channel_as_a_notice(monkeypatch):
    """The contract: title, urgency and body arrive on the notices channel, content-free."""
    monkeypatch.setenv("LIAISE_TEST_TOPIC", "some-topic")
    monkeypatch.setenv(ALLOW_UNDER_TEST_ENV, "1")  # the channel is injected below
    channel = RecordingChannel("rec")
    body = notice_body(NOTICE_ERROR, subject="example-app", case_ids=["example-app-1"], cause="timed_out")
    sent = notify("liaise: example-app-1 timed_out", body, priority="high",
                  topic_env="LIAISE_TEST_TOPIC", channel=channel)
    assert sent is True
    [entry] = channel.outbox
    notice = entry["notice"]
    assert (notice.title, notice.description, notice.urgency) == (
        "liaise: example-app-1 timed_out", body, "high")
    assert notice.reveal is True and notice.tags == ()


def test_each_notification_is_its_own_notice(monkeypatch):
    monkeypatch.setenv("LIAISE_TEST_TOPIC", "some-topic")
    monkeypatch.setenv(ALLOW_UNDER_TEST_ENV, "1")
    channel = RecordingChannel("rec")
    for _ in range(2):
        notify("t", "b", topic_env="LIAISE_TEST_TOPIC", channel=channel)
    assert len({e["notice"].id for e in channel.outbox}) == 2


def test_notify_never_raises_when_the_channel_fails(monkeypatch):
    monkeypatch.setenv("LIAISE_TEST_TOPIC", "some-topic")
    monkeypatch.setenv(ALLOW_UNDER_TEST_ENV, "1")

    class Broken(RecordingChannel):
        def send(self, notice, **kwargs):
            raise OSError("unreachable")

    assert notify("title", "body", topic_env="LIAISE_TEST_TOPIC", channel=Broken("b")) is False


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


def test_the_real_ntfy_path_posts_the_topic_title_priority_and_body(monkeypatch):
    """What reaches the server: the topic is read from the variable when sending."""
    monkeypatch.setenv("LIAISE_TEST_TOPIC", "some-topic")
    monkeypatch.setenv(ALLOW_UNDER_TEST_ENV, "1")
    seen = []

    def opener(request, timeout=None):
        seen.append((request.full_url, json.loads(request.data)))
        return _Response()

    channel = ntfy_channel(
        topic_env="LIAISE_TEST_TOPIC", base_url="https://ntfy.example", opener=opener
    )
    assert notify("a title", "a body", priority="high", topic_env="LIAISE_TEST_TOPIC", channel=channel)
    [(url, payload)] = seen
    assert url == "https://ntfy.example"
    assert (payload["topic"], payload["title"], payload["message"], payload["priority"]) == (
        "some-topic", "a title", "a body", 4)


def test_the_topic_variable_is_read_at_send_time_and_unset_means_no_send(monkeypatch):
    monkeypatch.delenv("LIAISE_TEST_TOPIC", raising=False)
    monkeypatch.setenv(ALLOW_UNDER_TEST_ENV, "1")
    channel = ntfy_channel(topic_env="LIAISE_TEST_TOPIC", opener=lambda *a, **k: _Response())
    assert notify("t", "b", topic_env="LIAISE_TEST_TOPIC", channel=channel) is False


def test_the_default_sender_sends_nothing_under_pytest_even_with_a_topic_and_no_fake(
    monkeypatch,
):
    """The guard: a test that forgot to inject its channel must not push (liaise#76)."""
    monkeypatch.setenv("LIAISE_TEST_TOPIC", "some-topic")
    monkeypatch.delenv(ALLOW_UNDER_TEST_ENV, raising=False)
    assert under_test()
    channel = RecordingChannel("rec")
    assert notify("title", "body", topic_env="LIAISE_TEST_TOPIC", channel=channel) is False
    assert channel.outbox == []


def test_the_owner_can_mark_a_process_as_under_test(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv(UNDER_TEST_ENV, raising=False)
    assert not under_test()
    monkeypatch.setenv(UNDER_TEST_ENV, "1")
    assert under_test()
