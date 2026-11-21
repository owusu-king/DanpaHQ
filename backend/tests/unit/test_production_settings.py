"""Production settings on Render (render.yaml).

Loaded in a fresh interpreter, because the module reads the environment once at
import and the test process already runs on the test settings.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]

SECRETS = {
    key: f"test-{key.lower()}"
    for key in (
        "DJANGO_SECRET_KEY",
        "OTP_PEPPER",
        "ACCESS_TOKEN_KEY",
        "NATIONAL_ID_PEPPER",
        "UNIT_ACCESS_CODE_PEPPER",
        "PASSPORT_SHARE_PEPPER",
        "MANAGEMENT_CSRF_KEY",
        "RUNTIME_CONFIG_ENCRYPTION_KEY",
        "STORAGE_SIGNING_KEY",
        "RESEND_API_KEY",
        "WEB_RELAY_SECRET",
    )
}

PROBE = (
    "import json, config.settings.production as s; "
    "print(json.dumps({'hosts': s.ALLOWED_HOSTS, 'csrf': s.CSRF_TRUSTED_ORIGINS, "
    "'exempt': s.SECURE_REDIRECT_EXEMPT, 'redirect': s.SECURE_SSL_REDIRECT, "
    "'scan': s.FILE_SCAN_MODE, 'environment': s.ENVIRONMENT}))"
)


def production_env(**extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS", "RENDER_EXTERNAL_HOSTNAME"}
    }
    env.update(SECRETS)
    env["DJANGO_SECRET_KEY"] = "test-only-4ab7e962-f31c-45d0-b870-9e2a50c41d7f-6a7c52fdb903"
    env["CORS_ALLOWED_ORIGINS"] = "https://danpahq.netlify.app"
    # Keep the probe independent of docker-compose's development overrides.
    env["FILE_SCAN_MODE"] = "strict"
    env["EMAIL_BACKEND"] = "apps.identity.email_backend.ResendEmailBackend"
    env.update(extra)
    return env


def load(*, probe: str = PROBE, **extra: str) -> subprocess.CompletedProcess:
    # Our own interpreter running a fixed probe; nothing here is untrusted input.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=BACKEND,
        env=production_env(**extra),
        capture_output=True,
        text=True,
    )


def test_render_names_the_host_so_it_need_not_be_repeated():
    result = load(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com")
    assert result.returncode == 0, result.stderr
    settings = json.loads(result.stdout)
    assert settings["hosts"] == ["danpahq-api.onrender.com"]
    assert settings["csrf"] == ["https://danpahq-api.onrender.com"]
    assert settings["environment"] == "production"


def test_staging_dispatches_outbox_less_often_without_changing_production():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api-staging.onrender.com",
        probe=(
            "from config.settings import production, staging; "
            "for_envs = (staging, production); "
            "print(*(s.CELERY_BEAT_SCHEDULE['outbox-dispatch']['schedule'].total_seconds() "
            "for s in for_envs))"
        ),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["15.0", "5.0"]


def test_a_custom_domain_is_kept_beside_the_render_host():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com",
        ALLOWED_HOSTS="api.danpahq.com",
        CSRF_TRUSTED_ORIGINS="https://api.danpahq.com",
    )
    settings = json.loads(result.stdout)
    assert settings["hosts"] == ["api.danpahq.com", "danpahq-api.onrender.com"]
    assert settings["csrf"] == ["https://api.danpahq.com", "https://danpahq-api.onrender.com"]


@pytest.mark.parametrize("missing", ["hosts", "csrf"])
def test_no_known_host_stops_the_deploy(missing):
    extra = {"ALLOWED_HOSTS": "api.danpahq.com", "CSRF_TRUSTED_ORIGINS": "https://api.danpahq.com"}
    extra.pop("ALLOWED_HOSTS" if missing == "hosts" else "CSRF_TRUSTED_ORIGINS")
    result = load(**extra)
    assert result.returncode != 0
    assert "ImproperlyConfigured" in result.stderr


def test_only_the_health_check_skips_the_https_redirect():
    # Render probes over plain HTTP; a 4xx there would cancel the deploy.
    result = load(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com")
    settings = json.loads(result.stdout)
    assert settings["redirect"] is True
    assert settings["exempt"] == [r"^healthz$", r"^api/v1/healthz/$"]


def test_production_rejects_unscanned_upload_bypass():
    result = load(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com", FILE_SCAN_MODE="permissive")
    assert result.returncode != 0
    assert "permissive is unsafe" in result.stderr


def test_r2_refuses_the_unsupported_post_upload_mode():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com",
        S3_ENDPOINT_URL="https://account.r2.cloudflarestorage.com", S3_UPLOAD_METHOD="post",
    )
    assert result.returncode != 0
    assert "R2 requires S3_UPLOAD_METHOD=put" in result.stderr


def test_r2_accepts_the_signed_put_upload_mode():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com",
        S3_ENDPOINT_URL="https://account.r2.cloudflarestorage.com", S3_UPLOAD_METHOD="put",
    )
    assert result.returncode == 0, result.stderr


def test_cloudmersive_requires_a_key():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com", FILE_SCAN_MODE="cloudmersive"
    )
    assert result.returncode != 0
    assert "CLOUDMERSIVE_API_KEY" in result.stderr


def test_resend_requires_a_key():
    result = load(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com", RESEND_API_KEY="")
    assert result.returncode != 0
    assert "RESEND_API_KEY" in result.stderr


def test_management_email_can_bootstrap_without_a_deployment_provider_key():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com",
        EMAIL_BACKEND="apps.identity.email_backend.ManagementEmailBackend",
        RESEND_API_KEY="",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("key", ["OTP_PEPPER", "ACCESS_TOKEN_KEY", "PASSPORT_SHARE_PEPPER"])
def test_blank_signing_secrets_stop_the_deploy(key):
    result = load(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com", **{key: "  "})
    assert result.returncode != 0
    assert key in result.stderr


def test_production_rejects_console_email():
    result = load(
        RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com",
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend",
    )
    assert result.returncode != 0
    assert "real delivery backend" in result.stderr


@pytest.mark.parametrize(
    "settings_module", ["config.settings.production", "config.settings.staging"]
)
def test_django_deployment_checks_pass_with_complete_production_settings(settings_module):
    result = subprocess.run(  # noqa: S603
        [sys.executable, "manage.py", "check", "--deploy", f"--settings={settings_module}"],
        cwd=BACKEND,
        env=production_env(RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com"),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "System check identified no issues" in result.stdout + result.stderr


def test_staging_retains_production_security_and_reports_its_environment():
    probe = (
        "import json, config.settings.staging as s; "
        "print(json.dumps({'environment': s.ENVIRONMENT, 'debug': s.DEBUG, "
        "'mfa': s.ADMIN_MFA_REQUIRED, 'storage': s.STORAGE_BACKEND, "
        "'secure_cookies': s.SESSION_COOKIE_SECURE}))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=BACKEND,
        env=production_env(RENDER_EXTERNAL_HOSTNAME="danpahq-api-staging.onrender.com"),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "environment": "staging",
        "debug": False,
        "mfa": True,
        "storage": "s3",
        "secure_cookies": True,
    }


def test_deploy_check_fails_until_the_web_relay_secret_is_set():
    """Browsers would otherwise all share the relay's address for rate limits."""
    result = subprocess.run(
        [sys.executable, "manage.py", "check", "--deploy", "--fail-level", "WARNING",
         "--settings=config.settings.production"],
        cwd=BACKEND,
        env=production_env(
            RENDER_EXTERNAL_HOSTNAME="danpahq-api.onrender.com", WEB_RELAY_SECRET=""
        ),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "core.W001" in result.stderr
