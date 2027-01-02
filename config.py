import os

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


def s3_setting(name, legacy, default=None):
    """An object-storage setting, from its S3_* name or its older MINIO_* one.

    S3_ENDPOINT is the switch: once it is set, each S3_* name wins (falling back
    to its MINIO_* name); until then only the MINIO_* names count. That lets
    Garage's credentials sit in the Secret, ready for the setup and copy Jobs,
    while the app keeps using MinIO (which reads MINIO_ROOT_USER/PASSWORD
    itself) until the cutover adds S3_ENDPOINT to the configmap.
    """
    if os.environ.get("S3_ENDPOINT"):
        value = os.environ.get(name) or os.environ.get(legacy)
    else:
        value = os.environ.get(legacy)
    return value or default


class Config:
    """Base configuration."""

    SECRET_KEY = os.environ.get("SECRET_KEY")
    if not SECRET_KEY:
        raise ValueError(
            "SECRET_KEY environment variable must be set. "
            "Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(48))'"
        )
    if len(SECRET_KEY) < 32:
        raise ValueError(
            "SECRET_KEY must be at least 32 characters. "
            "Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(48))'"
        )

    # Check if a full URI is provided. If not, build it from components.
    DATABASE_URI = os.environ.get("DATABASE_URI")
    if not DATABASE_URI:
        postgres_user = os.environ.get("POSTGRES_USER")
        postgres_password = os.environ.get("POSTGRES_PASSWORD")
        postgres_host = os.environ.get("POSTGRES_HOST")
        postgres_db = os.environ.get("POSTGRES_DB")

        if all([postgres_user, postgres_password, postgres_host, postgres_db]):
            DATABASE_URI = f"postgresql://{postgres_user}:{postgres_password}@{postgres_host}:5432/{postgres_db}"
        else:
            raise ValueError(
                "Database connection not configured. Set either DATABASE_URI or all POSTGRES_* variables."
            )

    # OIDC SSO Settings
    OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID")
    OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET")
    OIDC_ISSUER_URL = os.environ.get("OIDC_ISSUER_URL")

    # Authentik account sync (app/services/authentik_sync.py). With a token
    # set, d8-chat checks Authentik every AUTHENTIK_SYNC_INTERVAL_SECONDS and
    # deactivates anyone deactivated or deleted there (and mirrors their
    # groups). The API URL defaults to OIDC_ISSUER_URL's origin. The subject
    # field is the Authentik user field equal to the OIDC "sub" d8-chat stores
    # (uid for the provider's default "hashed user ID" subject mode).
    AUTHENTIK_API_TOKEN = os.environ.get("AUTHENTIK_API_TOKEN")
    AUTHENTIK_API_URL = os.environ.get("AUTHENTIK_API_URL")
    AUTHENTIK_SUBJECT_FIELD = os.environ.get("AUTHENTIK_SUBJECT_FIELD", "uid")
    AUTHENTIK_SYNC_INTERVAL_SECONDS = int(
        os.environ.get("AUTHENTIK_SYNC_INTERVAL_SECONDS", "60")
    )
    AUTHENTIK_SYNC_GROUPS = (
        os.environ.get("AUTHENTIK_SYNC_GROUPS", "true").lower() == "true"
    )

    # Object storage (any S3 API: Garage in k8s, MinIO in older setups).
    # Env: S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET_NAME, S3_SECURE,
    # S3_PUBLIC_URL, used only once S3_ENDPOINT is set (see s3_setting);
    # otherwise the MINIO_* names.
    MINIO_ENDPOINT = s3_setting("S3_ENDPOINT", "MINIO_ENDPOINT", "localhost:9000")
    MINIO_ACCESS_KEY = s3_setting("S3_ACCESS_KEY", "MINIO_ROOT_USER")
    MINIO_SECRET_KEY = s3_setting("S3_SECRET_KEY", "MINIO_ROOT_PASSWORD")
    MINIO_BUCKET_NAME = s3_setting("S3_BUCKET_NAME", "MINIO_BUCKET_NAME", "d8chat")
    MINIO_SECURE = s3_setting("S3_SECURE", "MINIO_SECURE", "False").lower() == "true"
    MINIO_PUBLIC_URL = s3_setting("S3_PUBLIC_URL", "MINIO_PUBLIC_URL")

    # Content-Security-Policy rollout (CSP_PLAN.md): "report" enforces the
    # loose policy and reports the strict one; "enforce" enforces the strict
    # one; "enforce-scripts" enforces only its script rules; "legacy" turns
    # reporting off. Switching back to "report" is the rollback for a bad
    # enforcement.
    CSP_MODE = os.environ.get("CSP_MODE", "report").strip().lower()

    # "true" lets Cloudflare Web Analytics' beacon through the CSP, for a
    # deployment behind Cloudflare with Web Analytics on. Off by default:
    # nobody else needs Cloudflare's origins in their policy.
    CSP_CLOUDFLARE_ANALYTICS = (
        os.environ.get("CSP_CLOUDFLARE_ANALYTICS", "false").strip().lower() == "true"
    )

    # Password-login rate limits (web /login and /api/v1/auth/login), per
    # client IP and per submitted username. Flask-Limiter syntax. Loosen them
    # only where brute force isn't a concern: the local cluster sets higher
    # ones so e2e runs, which all log in from one IP, don't lock it out.
    LOGIN_RATE_LIMIT = os.environ.get("LOGIN_RATE_LIMIT", "5 per minute; 50 per hour")
    LOGIN_USERNAME_RATE_LIMIT = os.environ.get(
        "LOGIN_USERNAME_RATE_LIMIT", "10 per minute; 50 per hour"
    )

    # Valkey Config for message broker
    VALKEY_URL = os.environ.get("VALKEY_URL")

    # Shared secret for the service-to-service /api/v1/internal/notify
    # endpoint. The helpdesk service (and any other internal caller) sends
    # this value in the X-Internal-Key header. If unset, the endpoint
    # rejects every request with 401.
    INTERNAL_NOTIFY_KEY = os.environ.get("INTERNAL_NOTIFY_KEY")

    # Uptime Kuma webhook (POST /api/v1/integrations/uptime-kuma). Uptime Kuma
    # sends this value as "Authorization: Bearer <key>" via the webhook's
    # Additional Headers. If unset, the endpoint rejects every request with
    # 401. Events are posted into UPTIME_KUMA_CHANNEL; DOWN events page the
    # on-call engineer when that channel has an escalation policy.
    UPTIME_KUMA_WEBHOOK_KEY = os.environ.get("UPTIME_KUMA_WEBHOOK_KEY")
    UPTIME_KUMA_CHANNEL = os.environ.get("UPTIME_KUMA_CHANNEL", "devops-uptime")
    # D8 posts website leads here through the internal notify endpoint, with a
    # page request that pages this channel's escalation policy ("Website
    # leads": the SDRs, then the CEO). D8's WEBSITE_LEADS_CHAT_CHANNEL must
    # name the same channel.
    WEBSITE_LEADS_CHANNEL = os.environ.get("WEBSITE_LEADS_CHANNEL", "website-leads")
    # D8's endpoint that takes an SDR's answer to a lead offer (on new-d8,
    # /api/d8-chat/lead-offers/respond). When set, the pager and the incident
    # card answer D8's lead pages (source "d8", the ka-ching) with Accept and
    # Reject instead of Acknowledge, and D8-Chat posts the answer there with
    # INTERNAL_NOTIFY_KEY in X-Internal-Key (app/services/lead_response.py).
    # Empty: Acknowledge and the "Open the lead in D8" link, as before.
    D8_LEAD_RESPONSE_URL = os.environ.get("D8_LEAD_RESPONSE_URL", "").strip()
    # The channel whose photos are for public use, as its topic says, and D8's
    # endpoint that takes them for its photo library (on new-d8,
    # /api/d8-chat/media), called with INTERNAL_NOTIFY_KEY in X-Internal-Key
    # (app/services/social_media.py). Empty URL: photos stay in the channel.
    SOCIAL_MEDIA_CHANNEL = os.environ.get("SOCIAL_MEDIA_CHANNEL") or "social-media"
    D8_MEDIA_URL = os.environ.get("D8_MEDIA_URL", "").strip()
    # Where a person's message to the Chief of Staff bot goes (D8's
    # /api/d8-chat/question), with INTERNAL_NOTIFY_KEY. Empty: nowhere.
    D8_QUESTION_URL = os.environ.get("D8_QUESTION_URL", "").strip()
    # The website relays the interview platform's events on the in-person day
    # here, each with a page request naming who has to act ("Interview day":
    # them, then the engineering managers). The website's setting must name
    # the same channel.
    INTERVIEW_DAY_CHANNEL = os.environ.get("INTERVIEW_DAY_CHANNEL", "interview-day")
    # Members of this group (SSO or local) get the on-call admin pages and may
    # acknowledge/resolve any incident, without being workspace admins.
    ONCALL_ADMIN_GROUP = os.environ.get("ONCALL_ADMIN_GROUP", "oncall-admin")

    # flask-sock passes these to simple_websocket.Server. Listing "d8_sec" as a
    # known subprotocol lets the API WebSocket route negotiate it back to the
    # client when the client offers it via the Sec-WebSocket-Protocol header.
    # The /ws/chat web route never offers a subprotocol, so this is a no-op
    # there.
    #
    # ping_interval makes the server send a WebSocket PING control frame every
    # 25s. Without it, an idle chat socket carries no traffic between messages,
    # so a reverse proxy / ingress / NAT (nginx default proxy_read_timeout is
    # 60s) silently drops the connection. The browser often never sees a close
    # frame, so the socket goes half-open: the client still thinks it's
    # connected and keeps sending frames into the void — the message is saved
    # nowhere and simply disappears, with no error, until a hard refresh builds
    # a fresh socket. The periodic ping keeps the connection warm through the
    # proxy and, if the peer really is gone, tears the socket down so the ws
    # extension reconnects (and resubscribes) instead of silently failing.
    # 25s stays comfortably under common 60s idle timeouts. Control frames are
    # invisible to the application/HTMX layer, so no client changes are needed.
    # max_message_size caps a single inbound WS frame at 128 KiB. Without it
    # simple_websocket buffers an unbounded incoming message, so one client can
    # make a worker allocate arbitrary memory. Chat messages and control frames
    # are tiny; attachments upload over HTTP, not the socket.
    SOCK_SERVER_OPTIONS = {
        "subprotocols": ["d8_sec"],
        "ping_interval": 25,
        "max_message_size": 131072,
    }

    # Session cookie hardening. The primary local dev workflow runs through k3s
    # at https://d8-chat.local, so SECURE=True is fine. If you need to run the
    # app over plain HTTP (e.g. `python3 run.py` direct), override
    # SESSION_COOKIE_SECURE=False locally.
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # The CSRF token is rendered into each page once (meta tag + hidden form
    # fields) and reused by every HTMX POST, reaction, and file upload for the
    # life of that page. Flask-WTF defaults WTF_CSRF_TIME_LIMIT to 3600s, so a
    # tab left open longer than an hour starts getting "CSRF token has expired"
    # 400s until a hard refresh. Disabling the time limit keeps the token valid
    # for the session lifetime — it's still bound to the session and SECRET_KEY,
    # so it stays CSRF-safe and is invalidated whenever the session is.
    WTF_CSRF_TIME_LIMIT = None

    # Canonical base URL used when generating links that leave the request
    # cycle (password reset emails, OIDC redirect_uri, push notifications). Set
    # this in production; if unset we fall back to url_for(_external=True),
    # which trusts the request Host header and is vulnerable to host-header
    # injection. Should not include a trailing slash, e.g. "https://chat.example.com".
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL")

    # Path to a Firebase service-account JSON file. When set, the push
    # service initializes firebase-admin and dispatches FCM notifications to
    # offline users' devices. When unset, push is disabled — self-hosters
    # who don't bring their own Firebase project still get a working chat.
    FIREBASE_CREDENTIALS_PATH = os.environ.get("FIREBASE_CREDENTIALS_PATH")

    # Branding shown to mobile clients via /api/v1/app-config. Override per
    # deployment without a code change.
    BRAND_SERVER_NAME = os.environ.get("BRAND_SERVER_NAME", "DevOcho")
    BRAND_LOGO_URL = os.environ.get("BRAND_LOGO_URL")
    BRAND_PRIMARY_COLOR = os.environ.get("BRAND_PRIMARY_COLOR", "#ec729c")
    BRAND_SSO_PROVIDER_NAME = os.environ.get(
        "BRAND_SSO_PROVIDER_NAME", "Sign in with SSO"
    )


class TestConfig(Config):
    """Configuration for testing."""

    TESTING = True
    # Use an in-memory SQLite database for tests to keep them fast and isolated
    DATABASE_URI = "sqlite:///:memory:"
    # Disable CSRF protection in testing forms
    WTF_CSRF_ENABLED = False
    # Use a dummy secret key for tests (must be ≥32 chars per the validator)
    SECRET_KEY = "test-secret-key-at-least-32-chars-long"
    # Make login easier for tests
    LOGIN_DISABLED = False

    # Provide dummy values for Minio so the app can initialize during tests.
    # The actual service will be mocked in the tests themselves.
    MINIO_ACCESS_KEY = "test-key"
    MINIO_SECRET_KEY = "test-secret"
    MINIO_ENDPOINT = "testhost:9000"
    MINIO_PUBLIC_URL = "http://testhost:9000"

    # Redis is mocked in tests, but the client is still built from this URL.
    # Set it here so the suite doesn't depend on a developer's .env (CI has none).
    VALKEY_URL = "redis://localhost:6379/0"

    # Disable rate limiting in tests so requests are never blocked
    RATELIMIT_ENABLED = False
    RATELIMIT_STORAGE_URI = "memory://"

    # Test client uses HTTP, so a Secure-only cookie would never be sent back.
    SESSION_COOKIE_SECURE = False

    # Fixed shared secret for the internal notify endpoint in tests.
    INTERNAL_NOTIFY_KEY = "test-internal-notify-key"

    # Fixed bearer key for the Uptime Kuma webhook in tests.
    UPTIME_KUMA_WEBHOOK_KEY = "test-uptime-kuma-key"
    UPTIME_KUMA_CHANNEL = "devops-uptime"
    WEBSITE_LEADS_CHANNEL = "website-leads"
    INTERVIEW_DAY_CHANNEL = "interview-day"
    # Off unless a test turns it on, whatever the developer's .env says.
    D8_LEAD_RESPONSE_URL = ""
    SOCIAL_MEDIA_CHANNEL = "social-media"
    D8_MEDIA_URL = ""
    D8_QUESTION_URL = ""
