"""The GitHub fake answers pending invitations as correspond's adapter does (#80)."""

from correspond.channels.github import (
    PENDING_INVITATION,
    UNLISTED_COLLABORATORS,
    UNLISTED_INVITATIONS,
)
from correspond.policies import owner_only

from liaise.testing import FakeGitHubChannel


def _refusal(channel: FakeGitHubChannel):
    ref = channel.parse_ref("example/notes#1")
    return owner_only(ref, channel.audience(ref))


def test_a_repository_the_account_does_not_administer_lists_no_invitations():
    channel = FakeGitHubChannel()
    classes = channel.audience(channel.parse_ref("example/notes")).classes
    assert {UNLISTED_COLLABORATORS, UNLISTED_INVITATIONS} <= set(classes)
    assert _refusal(channel)


def test_an_administered_repository_with_nobody_invited_is_owner_only():
    channel = FakeGitHubChannel()
    channel.administer("Example/Notes")
    assert _refusal(channel) is None


def test_a_pending_invitee_is_a_reader_and_owner_only_refuses():
    channel = FakeGitHubChannel()
    channel.administer("example/notes", invited=["bob"])
    found = channel.audience(channel.parse_ref("example/notes#1"))
    assert [(r.handle, r.authority == PENDING_INVITATION) for r in found.readers] == [
        ("example", False),
        ("bob", True),
    ]
    assert found.external is True
    assert "invitation to bob is pending" in _refusal(channel)
