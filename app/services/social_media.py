# app/services/social_media.py
"""The channel whose photos are for public use, sent on to D8's photo library.

Its topic tells everyone that what they post there may be published. D8 takes
that as the permission, so nothing from any other channel may be sent, and a
file goes only when the person who posted it also uploaded it: forwarding
somebody's private photo into the channel publishes nothing.

With ``D8_MEDIA_URL`` set, each photo posted there goes to D8 in the
background::

    POST {D8_MEDIA_URL}
    X-Internal-Key: <INTERNAL_NOTIFY_KEY>
    multipart form: file, email, message_id, text

D8 answers 201, or 200 for a file it already has, so sending one again is safe.
A 4xx is final (D8 doesn't know the person, or can't use the file). Anything
else is tried again after each of ``RETRY_SECONDS``.
"""

import time

import requests
from flask import current_app

from app.background import spawn_background
from app.conversation_id import parse_conversation_id
from app.models import Channel, Conversation
from app.services import minio_service

TOPIC = (
    "📣 PUBLIC USE: anything you post here can be published on DevOcho's "
    "social media and website. Only post photos you and the people in them "
    "are happy to make public."
)
DESCRIPTION = (
    "Share photos for DevOcho's social media and website. Every photo posted "
    "here goes to the photo library in D8 and may be published without asking "
    "you again. Don't post client information, screens with private data, or "
    "anyone who hasn't agreed. To have a photo taken out, ask Marketing."
)
# What D8's library takes. Other files stay in the channel.
SENT_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "video/mp4", "video/quicktime"}
)
TIMEOUT_SECONDS = 60
RETRY_SECONDS = (2, 15)


def ensure_channel(workspace, channel_name="social-media"):
    """The public channel, with the topic that makes its purpose clear. A
    channel that already has the name gets the topic and description too."""
    channel, created = Channel.get_or_create(
        workspace=workspace,
        name=channel_name,
        defaults={"is_private": False, "topic": TOPIC, "description": DESCRIPTION},
    )
    if not created:
        channel.topic = TOPIC
        channel.description = DESCRIPTION
        channel.save()
    Conversation.get_or_create(
        conversation_id_str=f"channel_{channel.id}", defaults={"type": "channel"}
    )
    return channel


def _is_public_channel(conversation):
    if conversation.type != "channel":
        return False
    parsed = parse_conversation_id(conversation.conversation_id_str)
    channel = Channel.get_or_none(Channel.id == parsed.channel_id)
    return (
        channel is not None
        and channel.name == current_app.config["SOCIAL_MEDIA_CHANNEL"]
    )


def share(message, sender):
    """Send the photos on ``message`` to D8 if it was posted in the channel.
    Never raises: the message is already sent."""
    config = current_app.config
    if not (config.get("D8_MEDIA_URL") and config.get("INTERNAL_NOTIFY_KEY")):
        return
    try:
        if not _is_public_channel(message.conversation):
            return
        files = [
            f
            for f in message.attachments
            if f.uploader_id == sender.id and f.mime_type in SENT_TYPES
        ]
        if files:
            spawn_background(_send_all, files, message, sender)
    except Exception:  # pylint: disable=broad-exception-caught
        current_app.logger.exception("sharing message %s with D8", message.id)


def _send_all(files, message, sender):
    for uploaded in files:
        try:
            _send(uploaded, message, sender)
        except Exception:  # pylint: disable=broad-exception-caught
            current_app.logger.exception("file %s not sent to D8", uploaded.id)


def _send(uploaded, message, sender):
    data = minio_service.read_file(uploaded.stored_filename)
    for wait in (*RETRY_SECONDS, None):
        problem = _post(uploaded, data, message, sender)
        if problem is None:
            return
        if wait is None:
            break
        time.sleep(wait)
    current_app.logger.error("file %s not sent to D8: %s", uploaded.id, problem)


def _post(uploaded, data, message, sender):
    """One try. None when D8 answered for good, else what went wrong."""
    try:
        res = requests.post(
            current_app.config["D8_MEDIA_URL"],
            files={"file": (uploaded.original_filename, data, uploaded.mime_type)},
            data={
                "email": sender.email,
                "message_id": str(message.id),
                "text": message.content or "",
            },
            headers={"X-Internal-Key": current_app.config["INTERNAL_NOTIFY_KEY"]},
            timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        return type(exc).__name__
    if res.ok:
        return None
    if 400 <= res.status_code < 500:
        # Never the payload: it carries the person's email.
        current_app.logger.warning(
            "D8 didn't take file %s: HTTP %s", uploaded.id, res.status_code
        )
        return None
    return f"HTTP {res.status_code}"
