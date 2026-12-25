"""0016_social_media_channel.py

The channel whose photos are for public use (``#social-media`` unless
``SOCIAL_MEDIA_CHANNEL`` says otherwise), with a topic that says so. D8-Chat
sends its photos to D8's photo library (app/services/social_media.py).

No schema change. If the channel exists already, it gets the topic and the
description; only photos posted from now on are sent.
"""

# pylint: disable=C0103

import os

from app.models import Workspace
from app.services import social_media


def migrate():
    """Seed the channel."""
    workspace = Workspace.get_or_none(Workspace.name == "DevOcho")
    if workspace is None:
        workspace = Workspace.select().order_by(Workspace.id).first()
    if workspace is None:
        # Nothing to seed against: a fresh init_db.py run creates it all.
        return
    social_media.ensure_channel(
        workspace, os.environ.get("SOCIAL_MEDIA_CHANNEL") or "social-media"
    )


def rollback():
    """Nothing to undo: the channel and its messages are history."""
