"""Photos posted in the public-use channel go to D8's library
(app/services/social_media.py)."""

import importlib

import pytest
import requests

from app.models import (
    Channel,
    ChannelMember,
    Conversation,
    MessageAttachment,
    UploadedFile,
    User,
    Workspace,
)
from app.routes import handle_inbound_message
from app.services import social_media

URL = "http://new-d8/api/d8-chat/media"


class Answer:
    def __init__(self, status_code):
        self.status_code = status_code
        self.ok = status_code < 400


@pytest.fixture
def d8(app, mocker):
    app.config["D8_MEDIA_URL"] = URL
    mocker.patch.object(social_media.minio_service, "read_file", return_value=b"photo")
    mocker.patch.object(social_media.time, "sleep")
    return mocker.patch.object(social_media.requests, "post", return_value=Answer(201))


@pytest.fixture
def channel():
    made = social_media.ensure_channel(Workspace.get(Workspace.name == "DevOcho"))
    ChannelMember.create(user=1, channel=made)
    return made


def _file(name="lunch.jpg", mime="image/jpeg", uploader=1):
    return UploadedFile.create(
        uploader=uploader,
        original_filename=name,
        stored_filename=f"stored-{name}",
        mime_type=mime,
        file_size_bytes=5,
    )


def _send(app, channel, *files, text="Friday lunch"):
    with app.test_request_context("/"):
        status, message, _ = handle_inbound_message(
            sender=User.get_by_id(1),
            conv_id_str=f"channel_{channel.id}",
            chat_text=text,
            attachment_file_ids=[f.id for f in files],
        )
    assert status == "ok"
    return message


def test_a_photo_goes_to_d8_with_who_posted_it(app, d8, channel):
    message = _send(app, channel, _file())
    d8.assert_called_once()
    assert d8.call_args.args == (URL,)
    sent = d8.call_args.kwargs
    assert sent["files"] == {"file": ("lunch.jpg", b"photo", "image/jpeg")}
    assert sent["data"] == {
        "email": "test@example.com",
        "message_id": str(message.id),
        "text": "Friday lunch",
    }
    assert sent["headers"] == {"X-Internal-Key": "test-internal-notify-key"}


def test_other_channels_and_other_files_stay_in_chat(app, d8, channel):
    general = Channel.get(Channel.name == "general")
    ChannelMember.get_or_create(user=1, channel=general)
    _send(app, general, _file("private.jpg"))
    _send(app, channel, _file("notes.pdf", "application/pdf"))
    _send(app, channel)
    d8.assert_not_called()


def test_someone_elses_photo_is_never_sent(app, d8, channel):
    other = User.create(username="ana", email="ana@example.com", display_name="Ana")
    message = _send(app, channel)
    MessageAttachment.create(message=message, attachment=_file("a.jpg", uploader=other))
    with app.test_request_context("/"):
        social_media.share(message, User.get_by_id(1))
    d8.assert_not_called()


def test_nothing_is_sent_without_the_setting(app, d8, channel):
    app.config["D8_MEDIA_URL"] = ""
    _send(app, channel, _file())
    d8.assert_not_called()


def test_it_tries_again_when_d8_is_down_but_not_when_d8_refuses(app, d8, channel):
    d8.side_effect = [requests.ConnectionError(), Answer(502), Answer(200)]
    _send(app, channel, _file("one.jpg"))
    assert d8.call_count == 3

    d8.reset_mock()
    d8.side_effect = [Answer(415), Answer(201)]
    _send(app, channel, _file("two.jpg"), _file("three.jpg"))
    assert d8.call_count == 2  # one refusal, then the next file

    d8.reset_mock()
    d8.side_effect = requests.ConnectionError()
    _send(app, channel, _file("four.jpg"))
    assert d8.call_count == 3


def test_a_storage_problem_does_not_stop_the_message(app, d8, channel):
    social_media.minio_service.read_file.side_effect = OSError("gone")
    _send(app, channel, _file())
    d8.assert_not_called()


def test_the_migration_makes_the_channel_and_says_it_is_public():
    migration = importlib.import_module("migrations.0016_social_media_channel")
    migration.migrate()
    channel = Channel.get(Channel.name == "social-media")
    assert "PUBLIC USE" in channel.topic
    assert not channel.is_private
    assert Conversation.get_or_none(conversation_id_str=f"channel_{channel.id}")

    Channel.update(topic="old").execute()
    migration.migrate()
    channel = Channel.get(Channel.name == "social-media")
    assert channel.topic == social_media.TOPIC
