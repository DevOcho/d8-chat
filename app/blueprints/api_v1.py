import datetime
import hmac
import os
import uuid
from functools import wraps

from flask import (
    Blueprint,
    Response,
    current_app,
    g,
    jsonify,
    request,
    stream_with_context,
)
from flask_limiter.util import get_remote_address
from itsdangerous import URLSafeTimedSerializer
from peewee import JOIN, fn
from PIL import Image, ImageOps
from playhouse.shortcuts import model_to_dict
from werkzeug.utils import secure_filename

from app import limiter, login_rate_limit, login_username_key, login_username_rate_limit
from app.access import (
    user_can_access_message,
    user_can_post,
    user_has_conversation_access,
)
from app.conversation_id import parse_conversation_id
from app.htmx_oob import message_list_append_oob
from app.models import (
    Channel,
    ChannelMember,
    Conversation,
    DeviceToken,
    Incident,
    Mention,
    Message,
    MessageAttachment,
    Poll,
    PollOption,
    Reaction,
    UploadedFile,
    User,
    UserConversationStatus,
    Vote,
    Workspace,
    WorkspaceMember,
    db,
    utc_now,
)
from app.routes import (
    broadcast_conversation_read,
    get_attachments_for_messages,
    get_reactions_for_messages,
    prepare_messages_for_render,
)
from app.services import minio_service
from app.services.image_processing import (
    heic_to_jpeg,
    image_dimensions,
    reencode_avatar,
)
from app.services.upload_validation import (
    ALLOWED_EXTENSIONS,
    AVATAR_EXTENSIONS,
    ValidationError,
    validate_upload,
)
from app.sso import oauth

api_v1_bp = Blueprint("api_v1", __name__)

# Whitelist of redirect URIs accepted by /auth/sso/exchange. Mobile clients use
# the custom scheme; web clients exchange via the regular SSO callback. Anything
# outside this set is rejected to prevent OAuth code interception.
ALLOWED_SSO_REDIRECT_URIS = frozenset({"d8chat://auth/callback"})


def _api_user_key():
    """
    Per-user rate-limit key for authenticated API endpoints.

    Used as the `key_func` on `@limiter.limit` decorators that are placed
    *below* `@api_token_required`, so `g.api_user` is populated by the time
    this runs. Falls back to the client's remote address if no user is
    attached — that fallback only matters for misconfigured routes since the
    auth decorator runs first.
    """
    user = getattr(g, "api_user", None)
    if user is not None:
        return f"api_user:{user.id}"
    return get_remote_address()


# --- Token Utilities ---


def generate_api_token(user_id):
    """Generates a secure, stateless token valid for 30 days."""
    s = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    return s.dumps({"user_id": user_id}, salt="api-token")


def verify_api_token(token, max_age=86400 * 30):
    """Verifies the token and returns the user_id if valid."""
    s = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    try:
        data = s.loads(token, salt="api-token", max_age=max_age)
        return data.get("user_id")
    except Exception:
        return None


def api_token_required(f):
    """Decorator to protect API routes with Bearer token authentication."""

    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            return jsonify({"error": "Missing or invalid token"}), 401

        token = auth_header.split(" ", 1)[1]

        # Strip the expected prefix if it exists
        if token.startswith("d8_sec_"):
            token = token[7:]

        user_id = verify_api_token(token)
        if not user_id:
            return jsonify({"error": "Invalid or expired token"}), 401

        user = User.get_active_by_id(user_id)
        if not user:
            return jsonify({"error": "User not found"}), 401

        # Store user in g for the request lifecycle
        g.api_user = user
        g.user = user
        return f(*args, **kwargs)

    return decorated


def _keys_match(expected, provided):
    """Constant-time shared-secret check; False when no key is configured.

    Compares bytes: ``hmac.compare_digest`` on ``str`` raises ``TypeError``
    for non-ASCII input, which turned a junk header into a 500 instead of 401.
    """
    if not expected:
        return False
    return hmac.compare_digest(expected.encode(), (provided or "").encode())


def user_to_dict(user):
    """Helper to serialize the User model for JSON responses."""
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "display_name": user.display_name,
        "avatar_url": user.avatar_url,
        "presence_status": user.presence_status,
    }


def serialize_message(message, reactions_map, attachments_map):
    """Helper to serialize a Message model for JSON responses."""

    # let's start with Polls since they can be a bit complex
    poll_data = None
    poll = message.poll_obj
    if poll is not None:
        # Fetch current API user's vote if authenticated
        user_vote = None
        if hasattr(g, "api_user") and g.api_user:
            user_vote = (
                Vote.select(Vote.option_id)
                .join(PollOption)
                .where((Vote.user == g.api_user) & (PollOption.poll == poll))
                .scalar()
            )

        poll_data = {
            "id": poll.id,
            "question": poll.question,
            "voted_option_id": user_vote,
            "options": list(
                {"id": opt.id, "text": opt.text, "count": opt.votes.count()}
                for opt in poll.options
            ),
        }

    # Handle the quoted message data, supporting both the newer quoted_message
    # field and the legacy parent_message fallback for quotes
    quoted_msg_obj = message.quoted_message or (
        message.parent_message if message.reply_type == "quote" else None
    )
    quoted_message_data = None
    if quoted_msg_obj:
        quoted_message_data = {
            "id": quoted_msg_obj.id,
            "content": quoted_msg_obj.content,
            "user": user_to_dict(quoted_msg_obj.user) if quoted_msg_obj.user else None,
        }

    # An Uptime Kuma DOWN message carries the incident it opened (the web's
    # in-message card). Only uptime-bot messages can, so others cost no query.
    from app.services import oncall_service

    incident = oncall_service.incident_for_message(message)

    return {
        "id": message.id,
        "conversation_id_str": message.conversation.conversation_id_str,
        "content": message.content,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "is_edited": message.is_edited,
        "is_deleted": message.is_deleted,
        "user": user_to_dict(message.user) if message.user else None,
        "reply_type": message.reply_type,
        "parent_message_id": message.parent_message_id,
        "quoted_message_id": message.quoted_message_id,
        "quoted_message": quoted_message_data,
        "reactions": reactions_map.get(message.id, list()),
        "attachments": attachments_map.get(message.id, list()),
        "thread_reply_count": message.thread_reply_count,
        "last_reply_at": message.last_reply_at.isoformat()
        if message.last_reply_at
        else None,
        "poll": poll_data,
        "incident": oncall_service.serialize_incident(incident) if incident else None,
    }


# --- File Upload Utilities ---

# 50MB upload limit
MAX_CONTENT_LENGTH = 50 * 1024 * 1024


def optimize_if_image(file_path, mime_type):
    """Resizes and compresses large images to save bandwidth and storage."""
    if not mime_type.startswith("image/"):
        return
    if "gif" in mime_type.lower():
        return  # Do not process GIFs, Pillow can break animations

    try:
        with Image.open(file_path) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
            img.save(file_path, optimize=True, quality=85)
    except Exception as e:
        current_app.logger.warning(f"Image optimization skipped/failed: {e}")


@api_v1_bp.route("/files/upload", methods=["POST"])
@api_token_required
@limiter.limit("20 per minute", key_func=_api_user_key)
def api_upload_file():
    """Uploads a file to Minio via the REST API and returns the file ID."""
    if "file" not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No selected file"}), 400

    original_filename = secure_filename(file.filename)
    if "." not in original_filename:
        return jsonify({"error": "File must have an extension."}), 400

    file_ext = original_filename.rsplit(".", 1)[1].lower()
    if file_ext not in ALLOWED_EXTENSIONS:
        return jsonify({"error": "File type not allowed."}), 400

    stored_filename = f"{uuid.uuid4()}.{file_ext}"
    temp_dir = os.path.join(current_app.instance_path, "temp_uploads")
    os.makedirs(temp_dir, exist_ok=True)
    temp_path = os.path.join(temp_dir, stored_filename)
    file.save(temp_path)

    try:
        # Sniff actual content; reject if the bytes don't match the extension.
        # Persisted MIME is the libmagic-detected one — never the client value.
        try:
            validated = validate_upload(temp_path, original_filename)
            temp_path, original_filename, mime_type = heic_to_jpeg(
                temp_path, original_filename, validated.sniffed_mime
            )
        except ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

        # Re-encode images to strip embedded payloads / EXIF / oversize.
        stored_filename = os.path.basename(temp_path)
        optimize_if_image(temp_path, mime_type)

        file_size = os.path.getsize(temp_path)
        if file_size > MAX_CONTENT_LENGTH:
            return jsonify({"error": "File exceeds maximum size limit"}), 400

        success = minio_service.upload_file(
            object_name=stored_filename,
            file_path=temp_path,
            content_type=mime_type,
        )
        if not success:
            return jsonify({"error": "Failed to upload file to storage"}), 500

        width, height = image_dimensions(temp_path, mime_type)
        new_file = UploadedFile.create(
            uploader=g.api_user,
            original_filename=original_filename,
            stored_filename=stored_filename,
            mime_type=mime_type,
            file_size_bytes=file_size,
            width=width,
            height=height,
        )
        return (
            jsonify(
                {
                    "file_id": new_file.id,
                    "message": "File uploaded successfully",
                    "url": new_file.url,
                    "original_filename": new_file.original_filename,
                    "mime_type": new_file.mime_type,
                    "width": new_file.width,
                    "height": new_file.height,
                }
            ),
            201,
        )
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _user_can_access_file(user, uploaded_file):
    """
    Returns True if `user` is allowed to read `uploaded_file`. Access is granted
    when the user uploaded the file, when the file is set as any user's avatar
    (avatars are public), or when the file is attached to a message in a
    conversation the user is a member of.
    """
    if uploaded_file.uploader_id == user.id:
        return True

    if User.select().where(User.avatar == uploaded_file).exists():
        return True

    attached_message_ids = MessageAttachment.select(MessageAttachment.message).where(
        MessageAttachment.attachment == uploaded_file
    )
    conversations = (
        Conversation.select()
        .join(Message, on=(Message.conversation == Conversation.id))
        .where(Message.id.in_(attached_message_ids))
        .distinct()
    )
    for conv in conversations:
        try:
            parsed = parse_conversation_id(conv.conversation_id_str)
        except ValueError:
            continue
        if parsed.type == "channel":
            if (
                ChannelMember.select()
                .where(
                    (ChannelMember.user == user)
                    & (ChannelMember.channel_id == parsed.channel_id)
                )
                .exists()
            ):
                return True
        elif parsed.type == "dm":
            if user.id in parsed.user_ids:
                return True

    return False


@api_v1_bp.route("/files/<int:file_id>/content", methods=["GET"])
@api_token_required
def api_get_file_content(file_id):
    """
    Proxies a file from Minio to the authenticated mobile client.
    Streams the bytes directly to avoid local dev DNS issues with presigned URLs.
    """
    try:
        uploaded_file = UploadedFile.get_by_id(file_id)
    except UploadedFile.DoesNotExist:
        return jsonify({"error": "File not found"}), 404

    if not _user_can_access_file(g.api_user, uploaded_file):
        return jsonify({"error": "File not found"}), 404

    # Use the internal Minio client to stream the object
    response = minio_service.minio_client_internal.get_object(
        current_app.config["MINIO_BUCKET_NAME"], uploaded_file.stored_filename
    )

    # A safe generator to ensure the Minio connection is released back to the pool
    def generate():
        try:
            for chunk in response.stream(32 * 1024):
                yield chunk
        finally:
            response.close()
            response.release_conn()

    return Response(
        stream_with_context(generate()),
        mimetype=uploaded_file.mime_type,
        headers={
            "Content-Disposition": f'inline; filename="{uploaded_file.original_filename}"',
            "Cache-Control": "private, max-age=3600",
        },
    )


@api_v1_bp.route("/app-config", methods=["GET"])
@limiter.limit("60 per minute")
def get_app_config():
    """Returns server configuration and SSO details for the mobile app launch screen."""
    sso_enabled = bool(current_app.config.get("OIDC_CLIENT_ID"))
    sso_auth_url = None

    if sso_enabled:
        redirect_uri = next(iter(ALLOWED_SSO_REDIRECT_URIS))
        try:
            # create_authorization_url() returns a dict, e.g.
            # {"nonce": ..., "url": ..., "state": ...} — NOT a tuple. Unpacking it
            # as a sequence iterates the keys, so the old `url, _state, *_ = ...`
            # put the literal string "nonce" into sso_auth_url. Read "url" by key.
            sso_auth_url = oauth.authentik.create_authorization_url(redirect_uri)["url"]
        except Exception as e:
            current_app.logger.warning(f"Could not generate SSO auth URL: {e}")

    return jsonify(
        {
            "server_name": current_app.config["BRAND_SERVER_NAME"],
            "logo_url": current_app.config.get("BRAND_LOGO_URL"),
            "primary_color": current_app.config["BRAND_PRIMARY_COLOR"],
            "password_auth_enabled": True,
            "sso_enabled": sso_enabled,
            "sso_provider_name": (
                current_app.config["BRAND_SSO_PROVIDER_NAME"] if sso_enabled else None
            ),
            "sso_auth_url": sso_auth_url,
            "version": "1.0.0",
        }
    ), 200


# --- Auth Endpoints ---


@api_v1_bp.route("/auth/login", methods=["POST"])
@limiter.limit(login_rate_limit)
@limiter.limit(login_username_rate_limit, key_func=login_username_key)
def api_login():
    """Standard username/password login for the API."""
    data = request.get_json() or {}
    username = data.get("username")
    password = data.get("password")

    user = User.get_or_none((User.username == username) | (User.email == username))
    # Treat deactivated accounts the same as wrong credentials — same response
    # body and status code so the API doesn't reveal account-status info.
    if user and user.is_active and user.check_password(password):
        # Prepend the requested identifier format
        token = "d8_sec_" + generate_api_token(user.id)
        return jsonify({"api_token": token, "user": user_to_dict(user)}), 200

    return jsonify({"error": "Invalid credentials"}), 401


@api_v1_bp.route("/auth/me", methods=["GET"])
@api_token_required
def get_me():
    """Returns the currently authenticated API user."""
    return jsonify({"user": user_to_dict(g.api_user)}), 200


@api_v1_bp.route("/auth/refresh", methods=["POST"])
@api_token_required
def refresh_api_token():
    """Swaps a still-valid token for a fresh 30-day one.

    Tokens expire 30 days after they were issued, and nothing else renews
    them: the mobile app calls this about once a day, so only a phone left
    unopened for 30 days has to sign in again. The old token stays valid
    until its own expiry (tokens are stateless), and a deactivated account
    gets the decorator's 401 like any other call.
    """
    token = "d8_sec_" + generate_api_token(g.api_user.id)
    return jsonify({"api_token": token}), 200


@api_v1_bp.route("/auth/sso/exchange", methods=["POST"])
@limiter.limit("20 per minute")
def sso_exchange():
    """Exchanges an OIDC authorization code for our internal API token."""
    from app.groups import sync_sso_groups
    from app.sso import _create_or_link_sso_user, groups_claim

    data = request.get_json() or dict()
    code = data.get("code")
    redirect_uri = data.get("redirect_uri")

    if not code or not redirect_uri:
        return jsonify({"error": "Missing code or redirect_uri"}), 400

    if redirect_uri not in ALLOWED_SSO_REDIRECT_URIS:
        current_app.logger.warning(
            f"SSO exchange rejected: disallowed redirect_uri {redirect_uri!r}"
        )
        return jsonify({"error": "redirect_uri is not allowed"}), 400

    try:
        # Fetch token using the authorization code and secret (server-side)
        token_response = oauth.authentik.fetch_access_token(
            redirect_uri=redirect_uri, code=code
        )
        # Parse the ID token claims from the response
        user_info = oauth.authentik.parse_id_token(token_response, nonce=None)
    except Exception as e:
        current_app.logger.error(f"API SSO Exchange Error: {e}")
        return jsonify({"error": "Authorization code is invalid or has expired"}), 401

    sso_id = user_info.get("sub")
    email = user_info.get("email")
    display_name = user_info.get("given_name")

    if not sso_id or not email:
        return jsonify({"error": "Invalid id_token payload"}), 401

    # Generate a safe base username from the email
    base_username = email.split("@")[0].lower().replace(".", "_")

    with db.atomic():
        # Leverage existing web SSO logic to link/create the user and auto-join channels
        user = _create_or_link_sso_user(sso_id, email, base_username, display_name)
        sync_sso_groups(user, groups_claim(token_response, user_info))

    # Same rule as the web callback: is_active is the local source of truth.
    # Without this, a deactivated account got a token that every other call
    # rejected, and the app bounced back to its login screen with no reason.
    if not user.is_active:
        current_app.logger.warning(
            f"SSO exchange rejected: account for sso_id={sso_id} is deactivated"
        )
        return jsonify({"error": "This account has been deactivated."}), 403

    token = "d8_sec_" + generate_api_token(user.id)
    return jsonify({"api_token": token, "user": user_to_dict(user)}), 200


@api_v1_bp.route("/workspaces", methods=["GET"])
@api_token_required
def get_workspaces():
    """Returns workspaces the user belongs to."""
    workspaces = (
        Workspace.select()
        .join(WorkspaceMember)
        .where(WorkspaceMember.user == g.api_user)
    )

    # We use 'only' to prevent infinite recursion traversing relationships
    results = [
        model_to_dict(w, only=[Workspace.id, Workspace.name, Workspace.created_at])
        for w in workspaces
    ]
    return jsonify({"workspaces": results}), 200


@api_v1_bp.route("/channels", methods=["GET"])
@api_token_required
def get_channels():
    """Returns channels the user is a member of with unread counts."""
    user_channels = (
        Channel.select()
        .join(ChannelMember)
        .where(ChannelMember.user == g.api_user)
        .order_by(Channel.name)
    )

    user_channels = list(user_channels)
    convs_by_str = {
        c.conversation_id_str: c
        for c in Conversation.select().where(
            Conversation.conversation_id_str.in_(
                [f"channel_{c.id}" for c in user_channels]
            )
        )
    }
    last_fields = _last_message_fields([c.id for c in convs_by_str.values()])

    results = []
    for channel in user_channels:
        conv_id_str = f"channel_{channel.id}"
        conv = convs_by_str.get(conv_id_str)

        unread_count = 0
        mention_count = 0

        if conv:
            status = UserConversationStatus.get_or_none(
                user=g.api_user, conversation=conv
            )
            last_read = status.last_read_timestamp if status else datetime.datetime.min

            mention_count = (
                Mention.select()
                .join(Message)
                .where(
                    (Mention.user == g.api_user)
                    & (Message.conversation == conv)
                    & (Message.created_at > last_read)
                )
                .count()
            )

            unread_count = (
                Message.select()
                .where(
                    (Message.conversation == conv)
                    & (Message.created_at > last_read)
                    & (Message.user != g.api_user)
                    & Message.in_timeline()
                )
                .count()
            )

        ch_dict = model_to_dict(
            channel,
            only=[
                Channel.id,
                Channel.name,
                Channel.topic,
                Channel.description,
                Channel.is_private,
            ],
        )
        ch_dict["unread_count"] = unread_count
        ch_dict["mention_count"] = mention_count
        ch_dict.update(
            last_fields.get(conv.id)
            if conv
            else {"last_message": None, "last_activity_at": None}
        )
        results.append(ch_dict)

    return jsonify({"channels": results}), 200


PREVIEW_LENGTH = 140


def _latest_messages(conversation_ids):
    """``{conversation_id: Message}``: each conversation's newest timeline
    message, with its author loaded, in two queries for any number of
    conversations."""
    if not conversation_ids:
        return {}
    latest_ids = (
        Message.select(fn.MAX(Message.id))
        .where(Message.conversation.in_(list(conversation_ids)) & Message.in_timeline())
        .group_by(Message.conversation)
    )
    return {
        m.conversation_id: m
        for m in Message.select(Message, User)
        .join(User, JOIN.LEFT_OUTER, on=(Message.user == User.id))
        .where(Message.id.in_(latest_ids))
    }


def _last_message_summary(message, with_attachments):
    """The home screen's preview of a conversation's last message, or None."""
    if message is None:
        return None
    if message.is_deleted:
        preview = "This message was deleted."
    else:
        from app.services.chat_service import plain_text

        preview = plain_text(message.content, limit=PREVIEW_LENGTH)
    return {
        "id": message.id,
        "content_preview": preview,
        "user": user_to_dict(message.user) if message.user_id else None,
        "created_at": message.created_at.isoformat(),
        "has_attachments": message.id in with_attachments,
    }


def _last_message_fields(conversation_ids):
    """``{conversation_id: {"last_message": ..., "last_activity_at": ...}}``."""
    latest = _latest_messages(conversation_ids)
    with_attachments = set()
    if latest:
        with_attachments = {
            a.message_id
            for a in MessageAttachment.select(MessageAttachment.message).where(
                MessageAttachment.message.in_([m.id for m in latest.values()])
            )
        }
    fields = {}
    for conv_id in conversation_ids:
        message = latest.get(conv_id)
        fields[conv_id] = {
            "last_message": _last_message_summary(message, with_attachments),
            "last_activity_at": message.created_at.isoformat() if message else None,
        }
    return fields


@api_v1_bp.route("/dms", methods=["GET"])
@api_token_required
def get_dms():
    """Returns active DM conversations for the user with unread counts.

    Mirrors the web sidebar (``routes.chat_interface``): a DM is shown only when
    it has had a message in the last 30 days OR has unread messages, and self-DMs
    (the current user) are excluded. Without these filters the mobile list drifted
    from the web's — it surfaced long-stale conversations and could list the user
    themselves — which is the "different set of people" the mobile team saw.
    """
    dm_convs = (
        Conversation.select()
        .join(UserConversationStatus)
        .where(
            (UserConversationStatus.user == g.api_user) & (Conversation.type == "dm")
        )
    )

    activity_cutoff = utc_now() - datetime.timedelta(days=30)
    dm_convs = list(dm_convs)
    last_fields = _last_message_fields([c.id for c in dm_convs])
    rows = []
    for conv in dm_convs:
        # Extract the partner ID from the string; skip self-DMs (no partner
        # other than the current user), matching the web's `uid != g.user.id`.
        try:
            user_ids = parse_conversation_id(conv.conversation_id_str).user_ids
        except ValueError:
            continue
        partner_id = next((uid for uid in user_ids if uid != g.api_user.id), None)
        if partner_id is None:
            continue
        partner = User.get_or_none(User.id == partner_id)
        if not partner:
            continue

        status = UserConversationStatus.get_or_none(user=g.api_user, conversation=conv)
        last_read = status.last_read_timestamp if status else datetime.datetime.min

        unread_count = (
            Message.select()
            .where(
                (Message.conversation == conv)
                & (Message.created_at > last_read)
                & (Message.user != g.api_user)
                & Message.in_timeline()
            )
            .count()
        )

        # Visibility: recent within 30 days OR has unread. Ordering: most recent
        # activity first, same as the web sidebar.
        fields = last_fields[conv.id]
        last_message = fields["last_message"]
        last_at = (
            datetime.datetime.fromisoformat(last_message["created_at"])
            if last_message
            else None
        )
        is_recent = last_at is not None and last_at >= activity_cutoff
        if not is_recent and unread_count == 0:
            continue

        rows.append(
            (
                last_at or datetime.datetime.min,
                {
                    "conversation_id_str": conv.conversation_id_str,
                    "other_user": user_to_dict(partner),
                    "unread_count": unread_count,
                    **fields,
                },
            )
        )

    rows.sort(key=lambda r: r[0], reverse=True)
    return jsonify({"dms": [r[1] for r in rows]}), 200


@api_v1_bp.route("/dms", methods=["POST"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def create_dm():
    """Get-or-create a DM conversation with another user (mobile parity with web).

    The web opens a DM lazily via ``dms.get_dm_chat`` (an HTMX/session route),
    which ``get_or_create``s the ``Conversation`` and both participants'
    ``UserConversationStatus`` rows. The JSON API had no equivalent, so mobile
    clients couldn't start a brand-new DM — ``get``/``post`` on
    ``/conversations/dm_x_y/messages`` 404'd until the conversation existed.

    Body: ``{"user_id": <int>}`` — the person to DM.

    Idempotent: returns the existing DM (200) if it's already there, otherwise
    creates it (201). Mirrors the DM-record half of ``get_dm_chat`` and, on a
    brand-new conversation, broadcasts the same ``dm_created`` event to the
    other user so their sidebar updates live.
    """
    from app.services import chat_service

    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")

    # Accept a JSON number or a numeric string; reject bools (which are ints)
    # and anything non-integer.
    if isinstance(user_id, bool):
        user_id = None
    elif isinstance(user_id, str) and user_id.strip().lstrip("-").isdigit():
        user_id = int(user_id)
    if not isinstance(user_id, int):
        return jsonify({"error": "A valid integer user_id is required"}), 400

    other_user = User.get_or_none(User.id == user_id)
    if not other_user:
        return jsonify({"error": "User not found"}), 404

    conv_id_str, conversation, created = chat_service.open_dm(g.api_user, other_user)
    status = UserConversationStatus.get(
        (UserConversationStatus.user == g.api_user)
        & (UserConversationStatus.conversation == conversation)
    )

    unread_count = (
        Message.select()
        .where(
            (Message.conversation == conversation)
            & (Message.created_at > status.last_read_timestamp)
            & (Message.user != g.api_user)
            & Message.in_timeline()
        )
        .count()
    )

    # On a brand-new conversation, notify the other user so their sidebar
    # updates live (the same frame the web's get_dm_chat sends). Already
    # existing DMs are left alone: idempotent.
    if created:
        chat_service.announce_new_dm(g.api_user, other_user, conv_id_str)

    return (
        jsonify(
            {
                "conversation_id_str": conv_id_str,
                "other_user": user_to_dict(other_user),
                "unread_count": unread_count,
            }
        ),
        201 if created else 200,
    )


@api_v1_bp.route("/conversations/<conv_id_str>/messages", methods=["GET"])
@api_token_required
def get_messages(conv_id_str):
    """Returns paginated messages for a conversation."""
    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404

    try:
        parsed = parse_conversation_id(conv_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403

    # Pagination, at most one cursor:
    #   before_message_id — the page of older history above it
    #   after_message_id  — the page of newer messages below it (fill a gap
    #                       after a reconnect, or scroll forward after a jump)
    #   around_message_id — a window centred on it (jump to a message)
    before_message_id = request.args.get("before_message_id", type=int)
    after_message_id = request.args.get("after_message_id", type=int)
    around_message_id = request.args.get("around_message_id", type=int)
    if (
        sum(
            c is not None
            for c in (before_message_id, after_message_id, around_message_id)
        )
        > 1
    ):
        return jsonify(
            {
                "error": "Use only one of before_message_id, after_message_id, around_message_id"
            }
        ), 400

    base_condition = (Message.conversation == conv) & (Message.in_timeline())

    messages = list()

    if after_message_id is not None:
        # Oldest first, the next 30 after the cursor; ids order by insert.
        messages = list(
            Message.select()
            .where(base_condition & (Message.id > after_message_id))
            .order_by(Message.id.asc())
            .limit(30)
        )
    elif around_message_id:
        # Fetch 15 messages before the target
        msgs_before = list(
            Message.select()
            .where(base_condition & (Message.id < around_message_id))
            .order_by(Message.created_at.desc())
            .limit(15)
        )
        msgs_before.reverse()

        # The target itself — only if it's in this conversation's timeline.
        # Fetched by id alone, any message from any conversation came back.
        target_msg = Message.get_or_none(
            base_condition & (Message.id == around_message_id)
        )

        # Fetch 15 messages after the target
        msgs_after = list(
            Message.select()
            .where(base_condition & (Message.id > around_message_id))
            .order_by(Message.created_at.asc())
            .limit(15)
        )

        messages.extend(msgs_before)
        if target_msg:
            messages.append(target_msg)
        messages.extend(msgs_after)
    else:
        query = Message.select().where(base_condition)
        if before_message_id:
            query = query.where(Message.id < before_message_id)

        fetched_msgs = list(query.order_by(Message.created_at.desc()).limit(30))
        # Reverse to chronological order (oldest to newest)
        fetched_msgs.reverse()
        messages.extend(fetched_msgs)

    # Efficiently fetch reactions and attachments in bulk
    reactions_map, attachments_map = prepare_messages_for_render(messages)

    results = list(
        (serialize_message(msg, reactions_map, attachments_map) for msg in messages)
    )
    return jsonify({"messages": results}), 200


@api_v1_bp.route("/conversations/<conv_id_str>/messages", methods=["POST"])
@api_token_required
@limiter.limit("60 per minute", key_func=_api_user_key)
def create_message(conv_id_str):
    """Creates a new message in a conversation via REST API.

    Goes through the same ``handle_inbound_message`` as the web and WebSocket
    sends, so access, the admins-only posting restriction, reference checks
    (parent / quote / attachments), broadcasts and notifications are
    identical on every path.
    """
    from app.routes import handle_inbound_message

    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404

    try:
        parsed = parse_conversation_id(conv_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json(silent=True) or {}
    content = data.get("content")
    if not content or not isinstance(content, str):
        return jsonify({"error": "Message content is required"}), 400

    status, new_message, _ = handle_inbound_message(
        sender=g.api_user,
        conv_id_str=conv_id_str,
        chat_text=content,
        parent_id=data.get("parent_message_id"),
        reply_type=data.get("reply_type"),
        attachment_file_ids=data.get("attachment_file_ids"),
        quoted_message_id=data.get("quoted_message_id"),
    )
    if status == "forbidden":
        return jsonify({"error": "You can't post to this conversation"}), 403
    if status == "bad_ref":
        return (
            jsonify({"error": "That reply, quote or attachment can't be used here"}),
            400,
        )
    if status != "ok":
        return jsonify({"error": "Message could not be sent"}), 400

    reactions_map = get_reactions_for_messages([new_message])
    attachments_map = get_attachments_for_messages([new_message])
    return jsonify(serialize_message(new_message, reactions_map, attachments_map)), 201


@api_v1_bp.route("/threads/<int:parent_message_id>", methods=["GET"])
@api_token_required
def get_thread(parent_message_id):
    """Returns a parent message and all its thread replies."""
    parent_msg = Message.get_or_none(Message.id == parent_message_id)
    if not parent_msg:
        return jsonify({"error": "Message not found"}), 404

    conv = parent_msg.conversation

    try:
        parsed = parse_conversation_id(conv.conversation_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403

    # Fetch thread replies chronologically
    replies = list(
        Message.select()
        .where(
            (Message.parent_message == parent_msg) & (Message.reply_type == "thread")
        )
        .order_by(Message.created_at.asc())
    )

    all_messages = [parent_msg] + replies
    reactions_map, attachments_map = prepare_messages_for_render(all_messages)

    return jsonify(
        {
            "parent_message": serialize_message(
                parent_msg, reactions_map, attachments_map
            ),
            "replies": [
                serialize_message(msg, reactions_map, attachments_map)
                for msg in replies
            ],
        }
    ), 200


@api_v1_bp.route("/messages/<int:message_id>/reactions", methods=["POST"])
@api_token_required
@limiter.limit("60 per minute", key_func=_api_user_key)
def toggle_reaction(message_id):
    """Toggles an emoji reaction on a message for the authenticated user."""
    from app.chat_manager import chat_manager

    message = Message.get_or_none(Message.id == message_id)
    if not message:
        return jsonify({"error": "Message not found"}), 404
    if not user_can_access_message(g.api_user, message):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    emoji = data.get("emoji", "").strip()
    if not emoji:
        return jsonify({"error": "emoji is required"}), 400

    existing = Reaction.get_or_none(
        Reaction.user == g.api_user,
        Reaction.message == message,
        Reaction.emoji == emoji,
    )
    if existing:
        existing.delete_instance()
    else:
        # A double tap races two creates; the second is a no-op, not a 500.
        Reaction.insert(
            user=g.api_user, message=message, emoji=emoji
        ).on_conflict_ignore().execute()

    reactions_map = get_reactions_for_messages([message])
    grouped_reactions = reactions_map.get(message.id, [])
    conv_id_str = message.conversation.conversation_id_str

    api_data = {
        "type": "reaction_updated",
        "data": {
            "message_id": message.id,
            "conversation_id_str": conv_id_str,
            "reactions": grouped_reactions,
        },
    }
    # Include the HTML fragment so web clients update too (parity with the web
    # /react endpoint); without it web clients received an empty payload.
    from flask import render_template

    from app.htmx_oob import oob_by_id

    reactions_html = render_template(
        "partials/reactions.html", message=message, grouped_reactions=grouped_reactions
    )
    broadcast_html = oob_by_id(
        f"reactions-container-{int(message.id)}", "innerHTML", reactions_html
    )
    chat_manager.broadcast(
        conv_id_str, {"_raw_html": broadcast_html, "api_data": api_data}
    )
    # The updated message rides along, so the app needn't wait for the echo.
    reactions_map, attachments_map = prepare_messages_for_render([message])
    return jsonify(
        {
            **api_data["data"],
            "message": serialize_message(message, reactions_map, attachments_map),
        }
    ), 200


@api_v1_bp.route("/messages/<int:message_id>", methods=["PATCH"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def edit_message(message_id):
    """Edits the content of a message. Only the author may edit."""
    from app.chat_manager import chat_manager

    message = Message.get_or_none(Message.id == message_id)
    if not message:
        return jsonify({"error": "Message not found"}), 404
    if message.user.id != g.api_user.id:
        return jsonify({"error": "Forbidden"}), 403
    if message.is_deleted:
        return jsonify({"error": "This message was deleted"}), 400

    data = request.get_json(silent=True) or {}
    content = data.get("content")
    new_content = content.strip() if isinstance(content, str) else ""
    if not new_content:
        return jsonify({"error": "content is required"}), 400

    message.content = new_content
    message.is_edited = True
    # Only the edited columns (see the web edit).
    message.save(only=[Message.content, Message.is_edited, Message.updated_at])

    reactions_map = get_reactions_for_messages([message])
    attachments_map = get_attachments_for_messages([message])
    message_data = serialize_message(message, reactions_map, attachments_map)
    conv_id_str = message.conversation.conversation_id_str

    api_data = {"type": "message_edited", "data": message_data}
    # Parity with the web edit path: send the re-rendered message HTML as an OOB
    # replace so web clients update in place, not just mobile.
    from flask import render_template

    edited_html = render_template(
        "partials/message.html",
        message=message,
        reactions_map=reactions_map,
        attachments_map=attachments_map,
        Message=Message,
    )
    broadcast_html = edited_html.replace(
        f'id="message-{message.id}"',
        f'id="message-{message.id}" hx-swap-oob="true"',
        1,
    )
    chat_manager.broadcast(
        conv_id_str, {"_raw_html": broadcast_html, "api_data": api_data}
    )
    return jsonify(message_data), 200


@api_v1_bp.route("/messages/<int:message_id>", methods=["DELETE"])
@api_token_required
def delete_message(message_id):
    """Deletes a message. Only the author may delete."""

    message = Message.get_or_none(Message.id == message_id)
    if not message:
        return jsonify({"error": "Message not found"}), 404
    if message.user.id != g.api_user.id:
        return jsonify({"error": "Forbidden"}), 403

    from app.routes import delete_message_and_broadcast

    delete_message_and_broadcast(message)
    return "", 204


# --- Conversation & Poll Endpoints ---


@api_v1_bp.route("/conversations/<conv_id_str>/members", methods=["GET"])
@api_token_required
def get_conversation_members(conv_id_str):
    """Returns a list of users in a conversation for @mention autocomplete."""
    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404

    try:
        parsed = parse_conversation_id(conv_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403

    if parsed.type == "channel":
        members = (
            User.select()
            .join(ChannelMember)
            .where(ChannelMember.channel_id == parsed.channel_id)
        )
    elif parsed.type == "dm":
        members = User.select().where(User.id.in_(list(parsed.user_ids)))
    else:
        return jsonify({"error": "Invalid conversation type"}), 400

    return jsonify({"members": [user_to_dict(user) for user in members]}), 200


@api_v1_bp.route("/conversations/<conv_id_str>/read", methods=["POST"])
@api_token_required
def mark_conversation_read(conv_id_str):
    """Marks a conversation as read and clears its badges on the user's other clients."""
    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404

    try:
        parsed = parse_conversation_id(conv_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403

    status, _ = UserConversationStatus.get_or_create(user=g.api_user, conversation=conv)
    status.last_read_timestamp = utc_now()
    status.save(
        only=[
            UserConversationStatus.last_read_timestamp,
            UserConversationStatus.updated_at,
        ]
    )

    # Always re-send the clear, even when nothing was unread: pub/sub is
    # at-most-once, so this heals a badge another client missed earlier.
    broadcast_conversation_read(g.api_user, conv)

    return "", 204


@api_v1_bp.route("/conversations/<conv_id_str>/polls", methods=["POST"])
@api_token_required
@limiter.limit("10 per minute", key_func=_api_user_key)
def create_poll(conv_id_str):
    """Creates a new poll message in a conversation."""
    from flask import render_template

    from app.chat_manager import chat_manager

    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404

    try:
        parsed = parse_conversation_id(conv_id_str)
    except ValueError:
        return jsonify({"error": "Malformed conversation id"}), 400

    if not user_has_conversation_access(g.api_user, parsed):
        return jsonify({"error": "Access denied"}), 403
    if not user_can_post(g.api_user, parsed):
        return jsonify({"error": "You can't post to this conversation"}), 403

    data = request.get_json() or {}
    question = data.get("question", "").strip()
    options = [opt.strip() for opt in data.get("options", []) if opt.strip()]

    if not question or len(options) < 2:
        return jsonify(
            {"error": "A question and at least two options are required."}
        ), 400

    with db.atomic():
        poll_message = Message.create(
            user=g.api_user, conversation=conv, content=f"[Poll]: {question}"
        )
        new_poll = Poll.create(message=poll_message, question=question)
        for option_text in options:
            PollOption.create(poll=new_poll, text=option_text)

    reactions_map = get_reactions_for_messages(list([poll_message]))
    attachments_map = get_attachments_for_messages(list([poll_message]))
    message_data = serialize_message(poll_message, reactions_map, attachments_map)

    new_message_html = render_template(
        "partials/message.html",
        message=poll_message,
        reactions_map=reactions_map,
        attachments_map=attachments_map,
        Message=Message,
    )
    broadcast_html = message_list_append_oob(conv_id_str, new_message_html)

    api_data = {"type": "new_message", "data": message_data}
    chat_manager.broadcast(
        conv_id_str, {"_raw_html": broadcast_html, "api_data": api_data}
    )

    return jsonify(message_data), 201


@api_v1_bp.route("/polls/<int:poll_id>/vote", methods=["POST"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def api_vote_on_poll(poll_id):
    """Casts or changes a vote on a poll."""
    from app.blueprints.polls import announce_votes, cast_vote

    poll = Poll.get_or_none(Poll.id == poll_id)
    if not poll:
        return jsonify({"error": "Poll not found"}), 404
    if not user_can_access_message(g.api_user, poll.message):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    option_id = data.get("option_id")

    option = PollOption.get_or_none(PollOption.id == option_id)
    if not option or option.poll_id != poll.id:
        return jsonify({"error": "Invalid option"}), 400

    cast_vote(g.api_user, poll, option)
    # Everyone else hears about it as message_edited (without this user's
    # choice); this user gets the message from their own point of view.
    _, message_data = announce_votes(poll, g.api_user)
    return jsonify(message_data), 200


# --- Search Endpoint ---


@api_v1_bp.route("/search", methods=["GET"])
@api_token_required
def api_search():
    """Searches messages, channels, and people across the workspace."""
    from app.access import accessible_conversations
    from app.blueprints.search import _get_message_context

    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "query parameter 'q' is required"}), 400

    limit = request.args.get("limit", 20, type=int)
    if limit > 50:
        limit = 50

    # 1. Search Messages
    accessible_convs_query = accessible_conversations(g.api_user)
    message_query = (
        Message.select(Message, User, Conversation)
        .join(User)
        .switch(Message)
        .join(Conversation)
        .where(
            Message.content.ilike(f"%{q}%"),
            Message.conversation.in_(accessible_convs_query),
        )
        .order_by(Message.created_at.desc())
        .limit(limit)
    )
    msg_results = list(message_query)
    msg_context = _get_message_context(msg_results, g.api_user)

    messages_out = list()
    for msg in msg_results:
        raw_name = msg_context.get(msg.id, "Unknown")
        # _get_message_context adds '# ' to channels; we strip it to match the mobile spec
        clean_name = raw_name.lstrip("# ")

        messages_out.append(
            {
                "id": msg.id,
                "content": msg.content,
                "created_at": msg.created_at.isoformat() if msg.created_at else None,
                "conversation_id_str": msg.conversation.conversation_id_str,
                "conversation_name": clean_name,
                "user": user_to_dict(msg.user),
            }
        )

    # 2. Search Channels
    user_private_channels_subquery = (
        Channel.select(Channel.id)
        .join(ChannelMember)
        .where((ChannelMember.user == g.api_user) & Channel.is_private)
    )
    channel_query = (
        Channel.select(Channel, fn.COUNT(ChannelMember.id).alias("member_count"))
        .join(ChannelMember, JOIN.LEFT_OUTER)
        .where(
            (Channel.name.ilike(f"%{q}%"))
            & ((~Channel.is_private) | (Channel.id.in_(user_private_channels_subquery)))
        )
        .group_by(Channel.id)
        .limit(limit)
    )

    channels_out = list()
    for ch in channel_query:
        channels_out.append(
            {
                "id": ch.id,
                "name": ch.name,
                "description": ch.description,
                "is_private": ch.is_private,
                "conv_id": f"channel_{ch.id}",
                "member_count": ch.member_count,
            }
        )

    # 3. Search People
    user_query = (
        User.select()
        .where((User.username.ilike(f"%{q}%")) | (User.display_name.ilike(f"%{q}%")))
        .limit(limit)
    )

    # Pre-fetch existing DMs to accurately map dm_conv_id
    existing_dms = (
        Conversation.select()
        .join(UserConversationStatus)
        .where(
            (Conversation.type == "dm") & (UserConversationStatus.user == g.api_user)
        )
    )
    dm_set = set(c.conversation_id_str for c in existing_dms)

    people_out = list()
    for u in user_query:
        # Construct the expected dm_conv_id string (IDs sorted ascending)
        user_ids = list((g.api_user.id, u.id))
        user_ids.sort()
        expected_dm_str = f"dm_{user_ids[0]}_{user_ids[1]}"
        dm_conv_id = expected_dm_str if expected_dm_str in dm_set else None

        people_out.append(
            {
                "id": u.id,
                "username": u.username,
                "display_name": u.display_name,
                "avatar_url": u.avatar_url,
                "presence_status": u.presence_status,
                "dm_conv_id": dm_conv_id,
            }
        )

    return jsonify(
        {
            "query": q,
            "messages": messages_out,
            "channels": channels_out,
            "people": people_out,
        }
    ), 200


# --- User Profile Endpoints ---


@api_v1_bp.route("/users/me", methods=["PATCH"])
@api_token_required
def update_me():
    """Updates the authenticated user's profile."""
    data = request.get_json() or dict()
    display_name = data.get("display_name")
    if display_name is not None:
        g.api_user.display_name = display_name
        g.api_user.save()
    return jsonify(user_to_dict(g.api_user)), 200


@api_v1_bp.route("/users/me/avatar", methods=["POST"])
@api_token_required
@limiter.limit("10 per minute", key_func=_api_user_key)
def update_avatar():
    """Uploads and sets a new avatar for the authenticated user."""
    from app.chat_manager import chat_manager

    file = request.files.get("file")
    if not file or file.filename == "":
        return jsonify({"error": "No file provided"}), 400

    original_filename = secure_filename(file.filename)
    temp_dir = os.path.join(current_app.instance_path, "temp_uploads")
    os.makedirs(temp_dir, exist_ok=True)
    temp_path = os.path.join(temp_dir, str(uuid.uuid4()))
    file.save(temp_path)

    try:
        # Avatars must be raster images; sniff the bytes to reject anything
        # else even if the extension and Content-Type lie.
        try:
            validate_upload(
                temp_path,
                original_filename,
                allowed_extensions=AVATAR_EXTENSIONS,
            )
        except ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

        # Re-encode through Pillow (strips embedded payloads) while keeping
        # animated GIFs animated. If Pillow can't open it, refuse — don't fall
        # through to storing the raw bytes as before.
        try:
            mime_type, ext = reencode_avatar(temp_path, (1920, 1920))
        except Exception as exc:
            current_app.logger.warning(f"Avatar re-encode failed: {exc}")
            return jsonify({"error": "Could not process image."}), 400

        stored_filename = f"{uuid.uuid4()}.{ext}"
        file_size = os.path.getsize(temp_path)

        success = minio_service.upload_file(
            object_name=stored_filename, file_path=temp_path, content_type=mime_type
        )
        if not success:
            return jsonify({"error": "Failed to upload file to storage"}), 500

        old_avatar_file = g.api_user.avatar
        new_file = UploadedFile.create(
            uploader=g.api_user,
            original_filename=original_filename,
            stored_filename=stored_filename,
            mime_type=mime_type,
            file_size_bytes=file_size,
        )
        g.api_user.avatar = new_file
        g.api_user.save()

        if old_avatar_file:
            try:
                minio_service.delete_file(old_avatar_file.stored_filename)
                old_avatar_file.delete_instance()
            except Exception as e:
                current_app.logger.warning(f"Failed to delete old avatar: {e}")

        chat_manager.broadcast_to_all(
            {
                "type": "avatar_update",
                "user_id": g.api_user.id,
                "avatar_url": g.api_user.avatar_url,
            }
        )

        return jsonify({"avatar_url": g.api_user.avatar_url}), 200
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


HELPDESK_BOT_USERNAME = "helpdesk-bot"
_PAGE_REQUEST_ERROR = (
    "page needs a key (up to 200 characters) and a title; details, an "
    "http(s) url, to (a list of 1 to 10 emails), escalate (true or false; "
    "false needs to) and offer (true or false) are optional"
)
_PAGE_RESOLVE_ERROR = (
    "key (up to 200 characters) and reason (accepted, expired, rejected or "
    "cancelled) are required; by (an email) is optional"
)


def _valid_page_to(to):
    """``page.to``: absent, or 1 to PAGE_TO_MAX emails."""
    from app.services import oncall_service

    if to is None:
        return True
    return (
        isinstance(to, list)
        and 0 < len(to) <= oncall_service.PAGE_TO_MAX
        and all(
            isinstance(email, str) and "@" in email and len(email) <= 254
            for email in to
        )
    )


def _valid_page_key(key):
    """A page request's ``key``, as notify and resolve take it."""
    return isinstance(key, str) and 0 < len(key) <= 200


def _valid_page_escalate(page):
    """``page.escalate``: absent (or null) or a boolean, and false only with
    ``to``."""
    escalate = page.get("escalate")
    if escalate is None:
        return True
    if not isinstance(escalate, bool):
        return False
    return escalate or page.get("to") is not None


def _valid_page_offer(page):
    """``page.offer``: absent (or null) or a boolean."""
    return page.get("offer") is None or isinstance(page.get("offer"), bool)


def _valid_page_request(page):
    """The ``page`` object of an internal notify, as handle_page_request reads
    it. Keys it doesn't know are ignored, not refused."""
    if not isinstance(page, dict):
        return False
    title = page.get("title")
    if not _valid_page_key(page.get("key")):
        return False
    if not (isinstance(title, str) and title.strip()):
        return False
    details, url = page.get("details"), page.get("url")
    if details is not None and not isinstance(details, str):
        return False
    if not _valid_page_to(page.get("to")) or not _valid_page_escalate(page):
        return False
    if not _valid_page_offer(page):
        return False
    return url is None or (
        isinstance(url, str) and url.startswith(("https://", "http://"))
    )


def _internal_key_ok():
    """The request carries ``INTERNAL_NOTIFY_KEY`` in ``X-Internal-Key``."""
    return _keys_match(
        current_app.config.get("INTERNAL_NOTIFY_KEY"),
        request.headers.get("X-Internal-Key", ""),
    )


def _valid_email(value):
    return isinstance(value, str) and "@" in value and len(value) <= 254


def _internal_dm(data):
    """``{"to": "<email>", "message": "<text>"}``: a DM to that person from the
    Chief of Staff bot (app/services/chief_of_staff.py). 404 when no active
    user has the email. A DM never pages."""
    from app.services import chief_of_staff

    message_text = data.get("message")
    if not _valid_email(data.get("to")) or not isinstance(message_text, str):
        return jsonify({"error": "to (an email) and message are required"}), 400
    if not message_text.strip():
        return jsonify({"error": "to (an email) and message are required"}), 400
    if data.get("page") is not None or data.get("channel_name") is not None:
        return jsonify({"error": "a DM takes to, not a channel or a page"}), 400
    person = chief_of_staff.recipient(data["to"])
    if person is None:
        return jsonify({"error": "No active user has that email"}), 404
    if chief_of_staff.send_dm(person, message_text) is None:
        return jsonify({"error": "Chief of Staff bot not provisioned"}), 500
    return jsonify({"ok": True}), 200


@api_v1_bp.route("/internal/notify", methods=["POST"])
@limiter.limit("120 per minute", key_func=get_remote_address)
def internal_notify():
    """Service-to-service hook that posts a message into a channel.

    Auth: shared secret in the ``X-Internal-Key`` header, compared in
    constant time against ``INTERNAL_NOTIFY_KEY`` from config. There is no
    logged-in user; the message is authored by a dedicated ``helpdesk-bot``
    User row (created by migration 0003 / ``init_db.py``).

    Body:
        ``{"channel_name": "<name>", "message": "<text>"}``, plus optionally
        ``"page": {"key": "<id>", "title": "<text>", "details": "<text>",
        "url": "https://…", "to": ["<email>", …], "escalate": false,
        "offer": true}`` to page
        the channel's escalation policy (D8's website leads, the website's
        interview day). A page request is posted as ``d8-bot`` and opens an
        incident (``oncall_service.handle_page_request``); ``key`` dedupes
        while that incident is open. ``to`` pages those people in place of the
        policy's first level, and the answer lists the emails that matched
        nobody (``unmatched``). Without a policy it is only posted.

        ``escalate`` (default true) false means D8 escalates, not the policy:
        ``to`` is required (400 without it), only those people are paged, and
        no level of the policy ever fires for the incident, nor the
        workspace-admin fallback. They are paged even when the channel has no
        policy (with the siren; a policy, levels or not, picks the alarm), but
        not when its policy's paging is switched off, and a ``to`` that
        matches nobody active is posted only (``incident_id`` null). D8 stops
        the page with ``POST /api/v1/internal/page/resolve``.

        ``offer`` (default false) true says D8 offered a lead to the people
        paged: with ``D8_LEAD_RESPONSE_URL`` set, they answer it with Accept
        and Reject (``lead_response``). D8's other lead pages ("wrote in
        again", a failed intake) leave it out and keep Acknowledge.

        Or ``{"to": "<email>", "message": "<text>"}``: a DM to that person
        from the ``chief-of-staff`` bot (D8's morning brief), never a page.

    Behaviour mirrors the user-facing message-create path so the message
    is persisted, mention/hashtag extraction runs, the message is
    broadcast over the WebSocket Pub/Sub layer, and unread
    badges/notifications fire for offline channel members.
    """
    from flask import render_template

    from app.chat_manager import chat_manager
    from app.services import chat_service, oncall_service

    if not _internal_key_ok():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    if data.get("to") is not None:
        return _internal_dm(data)
    channel_name = data.get("channel_name")
    message_text = data.get("message")
    if (
        not isinstance(channel_name, str)
        or not channel_name
        or not isinstance(message_text, str)
        or not message_text
    ):
        return jsonify({"error": "channel_name and message are required"}), 400
    page = data.get("page")
    if page is not None and not _valid_page_request(page):
        return jsonify({"error": _PAGE_REQUEST_ERROR}), 400

    # Channel names are unique per workspace, not globally. For the
    # current single-workspace deployment this picks the only match;
    # if multiple workspaces ever exist we'd extend the payload with a
    # workspace identifier rather than guess here.
    channel = (
        Channel.select()
        .where(Channel.name == channel_name)
        .order_by(Channel.id)
        .first()
    )
    if channel is None:
        return jsonify({"error": "Channel not found"}), 404

    conv_id_str = f"channel_{channel.id}"
    conv = Conversation.get_or_none(Conversation.conversation_id_str == conv_id_str)
    if conv is None:
        return jsonify({"error": "Channel conversation missing"}), 500

    if page is not None:
        try:
            result = oncall_service.handle_page_request(channel, message_text, page)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 500
        return jsonify({"ok": True, **result}), 200

    bot_user = User.get_or_none(User.username == HELPDESK_BOT_USERNAME)
    if bot_user is None:
        return jsonify({"error": "Helpdesk bot user not provisioned"}), 500

    new_message = chat_service.handle_new_message(
        sender=bot_user,
        conversation=conv,
        chat_text=message_text,
    )

    reactions_map = get_reactions_for_messages([new_message])
    attachments_map = get_attachments_for_messages([new_message])
    message_data = serialize_message(new_message, reactions_map, attachments_map)

    new_message_html = render_template(
        "partials/message.html",
        message=new_message,
        reactions_map=reactions_map,
        attachments_map=attachments_map,
        Message=Message,
    )
    broadcast_html = message_list_append_oob(conv_id_str, new_message_html)
    api_data = {"type": "new_message", "data": message_data}
    chat_manager.broadcast(
        conv_id_str, {"_raw_html": broadcast_html, "api_data": api_data}
    )

    chat_service.send_notifications_for_new_message(new_message, bot_user)

    return jsonify({"ok": True}), 200


@api_v1_bp.route("/internal/page/resolve", methods=["POST"])
@limiter.limit("120 per minute", key_func=get_remote_address)
def internal_page_resolve():
    """Service-to-service hook: D8 stops one of its pages.

    Auth: the ``X-Internal-Key`` shared secret, as ``internal_notify``.

    Body: ``{"key": "<the page key>", "reason": "accepted" | "expired" |
    "rejected" | "cancelled", "by": "<email>"}`` (``by`` optional: who
    accepted, rejected or cancelled it in D8). Resolves the open incident that
    ``POST /api/v1/internal/notify`` opened for that page ``key`` (the same
    dedupe), which stops the ringing on every device like any resolve, and
    records the reason and ``by`` on the incident's timeline; ``by`` is its
    ``resolved_by`` when it is an active user's email. Nothing is posted in
    the channel. See ``oncall_service.resolve_page``.

    Answers ``200 {"resolved": true}``, or ``200 {"resolved": false}`` when no
    incident for the key is open (already resolved, or never paged), so a
    retry is harmless. 400 on a bad key, reason or ``by``; 401 without the
    secret.
    """
    from app.services import oncall_service

    if not _internal_key_ok():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": _PAGE_RESOLVE_ERROR}), 400
    key, reason, by = data.get("key"), data.get("reason"), data.get("by")
    if (
        not _valid_page_key(key)
        or not isinstance(reason, str)
        or reason not in oncall_service.PAGE_RESOLVE_REASONS
        or (by is not None and not _valid_email(by))
    ):
        return jsonify({"error": _PAGE_RESOLVE_ERROR}), 400

    resolved = oncall_service.resolve_page(key, reason, by=by)
    return jsonify({"resolved": resolved}), 200


@api_v1_bp.route("/integrations/uptime-kuma", methods=["POST"])
@limiter.limit("120 per minute", key_func=get_remote_address)
def uptime_kuma_webhook():
    """Uptime Kuma "Webhook" notification target.

    Auth: ``Authorization: Bearer <UPTIME_KUMA_WEBHOOK_KEY>`` (set in Uptime
    Kuma's "Additional Headers"), compared in constant time. Unset key → 401.

    Body: Uptime Kuma's native payload, sent as ``application/json`` or as
    ``multipart/form-data`` with the JSON in a ``data`` field::

        {"heartbeat": {"status": 0, "msg": "...", ...},
         "monitor": {"id": 12, "name": "Acme site", "url": "https://...", ...},
         "msg": "[Acme site] [🔴 Down] ..."}

    ``heartbeat.status``: 0 DOWN, 1 UP, 2 PENDING, 3 MAINTENANCE. The event
    is posted into ``UPTIME_KUMA_CHANNEL`` as ``uptime-bot``; a DOWN opens an
    incident and pages the on-call engineer when the channel has an
    escalation policy, and the matching UP resolves it. See
    ``oncall_service.handle_uptime_kuma_event``.
    """
    import json

    from app.services import oncall_service

    expected_key = current_app.config.get("UPTIME_KUMA_WEBHOOK_KEY")
    auth_header = request.headers.get("Authorization", "")
    provided_key = auth_header[7:] if auth_header.startswith("Bearer ") else ""
    if not _keys_match(expected_key, provided_key):
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True)
    if payload is None and request.form.get("data"):
        try:
            payload = json.loads(request.form["data"])
        except ValueError:
            payload = None
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected an Uptime Kuma JSON payload"}), 400

    channel_name = current_app.config.get("UPTIME_KUMA_CHANNEL") or "devops-uptime"
    channel = (
        Channel.select()
        .where(Channel.name == channel_name)
        .order_by(Channel.id)
        .first()
    )
    if channel is None:
        return jsonify({"error": f"Channel #{channel_name} not found"}), 404
    if oncall_service.uptime_bot() is None:
        return jsonify({"error": "Uptime bot user not provisioned"}), 500

    result = oncall_service.handle_uptime_kuma_event(payload, channel)
    return jsonify({"ok": True, **result}), 200


# --- On-call (mobile) ---


def _api_incident_or_404(incident_id):
    incident = Incident.get_or_none(Incident.id == incident_id)
    if incident is None:
        return None, (jsonify({"error": "Incident not found"}), 404)
    return incident, None


@api_v1_bp.route("/oncall/me", methods=["GET"])
@api_token_required
def oncall_me():
    """The caller's on-call status, upcoming shifts and active pages."""
    from app.models import OnCallSchedule
    from app.services import oncall_service

    now = utc_now()
    status = oncall_service.oncall_status_for_user(g.api_user, now)
    upcoming = []
    for schedule in OnCallSchedule.select().order_by(OnCallSchedule.id):
        for shift in oncall_service.upcoming_shifts(schedule, now):
            rotation = shift["rotation_user"]
            mine = [o for o in shift["overrides"] if o.user_id == g.api_user.id]
            if (rotation and rotation.id == g.api_user.id) or mine:
                upcoming.append(
                    {
                        "schedule_id": schedule.id,
                        "schedule_name": schedule.name,
                        "start": shift["start_utc"].isoformat(),
                        "end": shift["end_utc"].isoformat(),
                        "is_rotation_turn": bool(
                            rotation and rotation.id == g.api_user.id
                        ),
                        "overrides": [
                            {
                                "id": o.id,
                                "user_id": o.user_id,
                                "start": o.start_at.isoformat(),
                                "end": o.end_at.isoformat(),
                                "reason": o.reason,
                            }
                            for o in shift["overrides"]
                        ],
                    }
                )
    return jsonify(
        {
            "on_call": (
                {
                    "schedule_id": status["schedule"].id,
                    "schedule_name": status["schedule"].name,
                    "until": status["until_utc"].isoformat(),
                }
                if status
                else None
            ),
            "upcoming_shifts": upcoming,
            "active_pages": [
                oncall_service.serialize_incident(i)
                for i in oncall_service.active_pages_for(g.api_user)
            ],
            # The app asks people who can be paged for the full pager setup.
            "can_be_paged": oncall_service.can_be_paged(g.api_user, now),
        }
    ), 200


@api_v1_bp.route("/oncall/incidents/active", methods=["GET"])
@api_token_required
def oncall_active_incidents():
    """Incidents currently paging the caller (state ``triggered``)."""
    from app.services import oncall_service

    return jsonify(
        {
            "incidents": [
                oncall_service.serialize_incident(i)
                for i in oncall_service.active_pages_for(g.api_user)
            ]
        }
    ), 200


@api_v1_bp.route("/oncall/incidents/<int:incident_id>", methods=["GET"])
@api_token_required
def oncall_incident_detail(incident_id):
    """One incident with its timeline. Visible to channel members and the chain."""
    from app.services import oncall_service

    incident, error = _api_incident_or_404(incident_id)
    if error:
        return error
    if not (
        user_has_conversation_access(
            g.api_user, parse_conversation_id(f"channel_{incident.channel_id}")
        )
        or oncall_service.user_in_chain(incident, g.api_user)
    ):
        return jsonify({"error": "Forbidden"}), 403
    data = oncall_service.serialize_incident(incident)
    data["events"] = [
        {
            "kind": row["event"].kind,
            "at": row["event"].created_at.isoformat(),
            "user_id": row["event"].user_id,
            "details": row["details"],
        }
        for row in oncall_service.incident_events(incident)
    ]
    return jsonify({"incident": data}), 200


@api_v1_bp.route("/oncall/incidents/<int:incident_id>/ack", methods=["POST"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def oncall_acknowledge(incident_id):
    """Acknowledge: stops paging and escalation for everyone."""
    from app.services import oncall_service

    incident, error = _api_incident_or_404(incident_id)
    if error:
        return error
    if not oncall_service.user_in_chain(incident, g.api_user):
        return jsonify(
            {"error": "You are not in this incident's escalation chain"}
        ), 403
    if not oncall_service.acknowledge_incident(incident, g.api_user):
        # Re-read: someone else just won, so the copy we loaded is stale.
        incident = Incident.get_by_id(incident.id)
        return jsonify(
            {
                "error": f"Incident is already {incident.state}",
                "incident": oncall_service.serialize_incident(incident),
            }
        ), 409
    incident = Incident.get_by_id(incident.id)
    return jsonify({"incident": oncall_service.serialize_incident(incident)}), 200


@api_v1_bp.route("/oncall/incidents/<int:incident_id>/resolve", methods=["POST"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def oncall_resolve(incident_id):
    """Resolve by hand (normally the monitor's UP event resolves it)."""
    from app.services import oncall_service

    incident, error = _api_incident_or_404(incident_id)
    if error:
        return error
    if not oncall_service.user_in_chain(incident, g.api_user):
        return jsonify(
            {"error": "You are not in this incident's escalation chain"}
        ), 403
    resolved = oncall_service.resolve_incident(incident, user=g.api_user)
    if resolved is None:
        incident = Incident.get_by_id(incident.id)
        return jsonify(
            {
                "error": "Incident is already resolved",
                "incident": oncall_service.serialize_incident(incident),
            }
        ), 409
    return jsonify({"incident": oncall_service.serialize_incident(resolved)}), 200


@api_v1_bp.route("/oncall/test-page", methods=["POST"])
@api_token_required
@limiter.limit("6 per minute", key_func=_api_user_key)
def oncall_test_page():
    """Ring the caller's own pager (WS frame + push to every device)."""
    from app.services import oncall_service

    oncall_service.send_test_page(g.api_user)
    return "", 204


_VALID_DEVICE_PLATFORMS = frozenset({"ios", "android"})
_MAX_DEVICE_TOKEN_LEN = 4096


@api_v1_bp.route("/users/me/devices", methods=["POST"])
@api_token_required
@limiter.limit("30 per minute", key_func=_api_user_key)
def register_device():
    """Register (or refresh) an FCM token for the calling user's device.

    Request: ``{"platform": "ios"|"android", "token": "<fcm token>"}``

    Upsert semantics: if the same token already exists under a different
    user (shared/reprovisioned device), the row is reassigned to the
    current user. Idempotent — the mobile app calls this on every login
    and whenever the OS rotates the FCM token.

    Returns 204. Token strings are capped at 4096 chars to avoid storing
    abusive payloads; real FCM tokens are well under 200.
    """
    data = request.get_json(silent=True) or {}
    platform = data.get("platform")
    token = data.get("token")

    if platform not in _VALID_DEVICE_PLATFORMS:
        return jsonify({"error": "platform must be 'ios' or 'android'"}), 400
    if not isinstance(token, str) or not token.strip():
        return jsonify({"error": "token is required"}), 400
    token = token.strip()
    if len(token) > _MAX_DEVICE_TOKEN_LEN:
        return jsonify({"error": "token is too long"}), 400

    existing = DeviceToken.get_or_none(DeviceToken.token == token)
    if existing:
        existing.user = g.api_user
        existing.platform = platform
        existing.last_used_at = utc_now()
        existing.save()
    else:
        DeviceToken.create(
            user=g.api_user,
            platform=platform,
            token=token,
            last_used_at=utc_now(),
        )

    return "", 204


@api_v1_bp.route("/users/me/devices", methods=["DELETE"])
@api_token_required
def unregister_device():
    """Remove an FCM token from the calling user's device list.

    Request: ``{"token": "<fcm token>"}``

    Returns 204 whether or not the token existed (idempotent — a client
    calling DELETE during logout shouldn't fail if the row was already
    pruned by an UNREGISTERED response).

    Only removes the token if it currently belongs to the calling user, so
    one user can't deregister another user's device by guessing tokens.
    """
    data = request.get_json(silent=True) or {}
    token = data.get("token")
    if not isinstance(token, str) or not token.strip():
        return jsonify({"error": "token is required"}), 400

    DeviceToken.delete().where(
        (DeviceToken.token == token.strip()) & (DeviceToken.user == g.api_user)
    ).execute()
    return "", 204


@api_v1_bp.route("/users/me/presence", methods=["POST"])
@api_token_required
def update_presence():
    """Updates the user's presence status and broadcasts the change."""
    from app.chat_manager import chat_manager

    data = request.get_json() or dict()
    status = data.get("status")
    valid_statuses = list(("online", "away", "busy"))

    if status not in valid_statuses:
        return jsonify({"error": "Invalid status"}), 400

    g.api_user.presence_status = status
    g.api_user.save()

    # Keep the activity set aligned with an explicit choice, same as the web
    # endpoint: online/busy means present, away means not.
    if status == "away":
        chat_manager.mark_inactive(g.api_user.id)
    else:
        chat_manager.mark_active(g.api_user.id)

    presence_class_map = {
        "online": "presence-online",
        "away": "presence-away",
        "busy": "presence-busy",
    }
    status_class = presence_class_map.get(status)

    chat_manager.broadcast_to_all(
        {
            "type": "presence_update",
            "user_id": g.api_user.id,
            "status_class": status_class,
            "status": status,
        }
    )

    return jsonify({"status": status}), 200
