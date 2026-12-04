"""Azure Key Vault, Application Insights, Easy Auth, and dashboard asset helpers."""
from base64 import b64decode
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
from uuid import UUID

import azure.functions as func
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

WEB_DIR = Path(__file__).resolve().parent / 'dashboard'
if not WEB_DIR.is_dir():
    WEB_DIR = Path(__file__).resolve().parents[1] / 'web'

# Isolate custom event emission so App Insights does not duplicate standard logs.
events = logging.getLogger('fantasy.events')
if os.environ.get('APPLICATIONINSIGHTS_CONNECTION_STRING'):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name=events.name, instrumentation_options={
        'azure_sdk': {'enabled': True},
    })
    events.setLevel(logging.INFO)
    events.propagate = False


@lru_cache(maxsize=4)
def _fetch_key_vault_secret(vault_url: str) -> str:
    client = SecretClient(vault_url=vault_url, credential=DefaultAzureCredential())
    return client.get_secret('fantasy-api-key').value


def get_api_key() -> str:
    """Return the API key from Azure Key Vault in production, or APP_API_KEY locally."""
    vault_url = os.environ.get('KEY_VAULT_URL')
    if vault_url:
        return _fetch_key_vault_secret(vault_url)
    if os.environ.get('WEBSITE_SITE_NAME'):
        return ''
    return os.environ.get('APP_API_KEY', '')


def authenticate_browser(req: func.HttpRequest, error_response):
    """Validate Microsoft Entra Easy Auth headers for signed-in dashboard requests."""
    origin = os.environ.get('DASHBOARD_ORIGIN', '')
    tenant = os.environ.get('DASHBOARD_TENANT_ID', '').lower()
    if (not origin or not tenant or not os.environ.get('WEBSITE_SITE_NAME')
            or os.environ.get('WEBSITE_AUTH_ENABLED', '').lower() != 'true'):
        return error_response('configuration_error', 'Cloud league sign-in is unavailable', 503)
    if req.headers.get('x-ms-client-principal-idp') != 'aad':
        return error_response('unauthorized', 'Sign in to open your Azure leagues', 401)
    try:
        principal = json.loads(b64decode(req.headers.get('x-ms-client-principal', ''), validate=True))
        claims = {claim['typ']: claim['val'] for claim in principal['claims']}
        actor = str(UUID(claims.get('oid') or claims['http://schemas.microsoft.com/identity/claims/objectidentifier']))
        issuer_tenant = str(UUID(claims.get('tid') or claims['http://schemas.microsoft.com/identity/claims/tenantid']))
    except (ValueError, KeyError, TypeError, AttributeError):
        return error_response('unauthorized', 'Sign in to open your Azure leagues', 401)
    allowed = {entry.strip() for entry in os.environ.get('DASHBOARD_ALLOWED_USERS', '').lower().split(',')}
    if issuer_tenant != tenant or actor not in allowed:
        return error_response('forbidden', 'This account has no access to the cloud league library', 403)
    if req.method != 'GET' and req.headers.get('origin') != origin:
        return error_response('forbidden', 'League changes must come from the signed-in dashboard', 403)
    return actor


def dashboard_html() -> func.HttpResponse:
    return func.HttpResponse((WEB_DIR / 'index.html').read_bytes(), mimetype='text/html',
                             charset='utf-8', headers={'Cache-Control': 'no-cache'})


def dashboard_asset(category: str, filename: str) -> func.HttpResponse:
    # Strict allowlist prevents path traversal and pairs content-hashed sprites with immutable caching.
    if category == 'rankings' and filename == 'REDRAFT-rankings.csv':
        mime, cache = 'text/csv', 'no-cache'
    elif category == 'facecards' and re.fullmatch(r'faces-[0-9a-f]{16}\.webp', filename):
        mime, cache = 'image/webp', 'public, max-age=31536000, immutable'
    else:
        return func.HttpResponse(status_code=404)
    path = WEB_DIR / 'data' / category / filename
    return (func.HttpResponse(path.read_bytes(), mimetype=mime, headers={'Cache-Control': cache})
            if path.is_file() else func.HttpResponse(status_code=404))
