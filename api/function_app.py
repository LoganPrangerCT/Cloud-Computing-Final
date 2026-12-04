"""HTTP API for saved league snapshots and batch validation."""
import hmac
import json
import logging
from uuid import UUID

import azure.functions as func

import cloud
from fantasy.rankings import has_unmatched_pick
from fantasy.sleeper_client import UpstreamError, UpstreamNotFoundError
from fantasy.sleeper_import import clean_id, import_sleeper_league
from fantasy.validation import ValidationError, require_fields, uploaded_snapshot
from repository import WriteConflict, make_repository, snapshot_id, utc_now

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)
MAX_BODY_BYTES = 2 * 1024 * 1024
repository = make_repository()


# Routes

@app.route(route='api/leagues', methods=['GET', 'POST'])
def leagues(req: func.HttpRequest) -> func.HttpResponse:
    action = list_leagues if req.method.upper() == 'GET' else create_league
    return run_request(req, action)


@app.route(route='api/leagues/{league_id}', methods=['GET', 'PUT', 'DELETE'])
def league(req: func.HttpRequest) -> func.HttpResponse:
    action = {'GET': read_league, 'PUT': replace_league, 'DELETE': delete_league}[req.method.upper()]
    return run_request(req, action)


@app.route(route='api/leagues/validate', methods=['PATCH'])
def validate_leagues_route(req: func.HttpRequest) -> func.HttpResponse:
    return run_request(req, validate_leagues)


@app.route(route='app/dashboard', methods=['GET'])
def dashboard(req: func.HttpRequest) -> func.HttpResponse:
    return cloud.dashboard_html()


@app.route(route='app/data/{category}/{filename}', methods=['GET'])
def dashboard_asset(req: func.HttpRequest) -> func.HttpResponse:
    return cloud.dashboard_asset(req.route_params['category'], req.route_params['filename'])


@app.route(route='app/library', methods=['GET', 'POST'])
def dashboard_library(req: func.HttpRequest) -> func.HttpResponse:
    return run_browser_request(req, list_leagues if req.method == 'GET' else create_league)


@app.route(route='app/library/{league_id}', methods=['GET', 'PUT', 'DELETE'])
def dashboard_league(req: func.HttpRequest) -> func.HttpResponse:
    action = {'GET': read_league, 'PUT': replace_league, 'DELETE': delete_league}[req.method]
    return run_browser_request(req, action)


# Request handling and authentication

def run_request(req, action):
    """Authenticate an API-key request and translate failures into HTTP responses."""
    return handle_errors(lambda r: check_api_key(r) or action(r), req)


def run_browser_request(req, action):
    """Authenticate a signed-in dashboard request and scope operations to that user."""
    actor = cloud.authenticate_browser(req, error_response)
    if isinstance(actor, func.HttpResponse):
        return actor
    response = handle_errors(lambda r: action(r, actor), req)
    if response.status_code == 201 and 'Location' in response.headers:
        response.headers['Location'] = response.headers['Location'].replace('/api/leagues/', '/app/library/', 1)
    return response


def handle_errors(action, req):
    try:
        return action(req)
    except WriteConflict:
        return error_response('conflict', 'League changed concurrently; retry', 409)
    except ValidationError as exc:
        return error_response('validation_error', str(exc), 400)
    except UpstreamNotFoundError as exc:
        return error_response('not_found', str(exc), 404)
    except UpstreamError as exc:
        return error_response('upstream_error', str(exc), exc.status_code)
    except Exception:
        logging.exception('API request failed unexpectedly')
        return error_response('internal_error', 'An unexpected error occurred', 500)


def check_api_key(req):
    supplied = req.headers.get('x-api-key', '')
    try:
        key = cloud.get_api_key()
    except Exception:
        logging.exception('API key retrieval failed')
        return error_response('configuration_error', 'API authentication is unavailable', 503)
    if not key.strip() or key.strip() == 'REPLACE_WITH_A_RANDOM_LOCAL_KEY':
        return error_response('configuration_error', 'API authentication is not configured', 503)
    if not hmac.compare_digest(supplied.encode('utf-8'), key.encode('utf-8')):
        return error_response('unauthorized', 'A valid x-api-key header is required', 401)
    return None


# League operations

def public_record(saved):
    return {key: value for key, value in saved.items() if key != '_owner'}


def get_owned_league(league_id, owner):
    record = repository.get(league_id)
    return record if owner is None or (record and record.get('_owner') == owner) else None


def has_unmatched_picks(league_data):
    return any(has_unmatched_pick(team['picks']) for team in league_data['teams'])


def list_leagues(req, owner=None):
    records = repository.all(owner)
    if owner is not None:
        return json_response([{k: r.get(k) for k in ('id', 'leagueName', 'leagueId', 'updatedAt')} for r in records])
    return json_response([public_record(r) for r in records])


def create_league(req, owner=None):
    selection = read_json(req)
    league_id = extract_league_id(selection)
    if league_id and repository.get(snapshot_id(league_id, owner)) is not None:
        return league_conflict()
    saved = repository.create(import_requested_league(selection, league_id), owner)
    if saved is None:  # Another request may have saved this league during import.
        return league_conflict()
    return json_response(public_record(saved), 201, {'Location': f'/api/leagues/{saved["id"]}'})


def read_league(req, owner=None):
    saved = get_owned_league(read_league_id(req), owner)
    if saved is None:
        return error_response('not_found', 'League not found', 404)
    return json_response(public_record(saved))


def replace_league(req, owner=None):
    league_id = read_league_id(req)
    old = get_owned_league(league_id, owner)
    if old is None:
        return error_response('not_found', 'League not found', 404)
    selection = read_json(req)
    source_id = extract_league_id(selection)
    snapshot = import_requested_league(selection, source_id or old.get('leagueId'))
    saved = repository.replace(league_id, snapshot)
    if saved is None:  # Another request may have deleted it during import.
        return error_response('not_found', 'League not found', 404)
    return json_response(public_record(saved))


def delete_league(req, owner=None):
    league_id = read_league_id(req)
    if not repository.delete(league_id, owner=owner):
        return error_response('not_found', 'League not found', 404)
    return json_response({'id': league_id, 'deleted': True})


def validate_leagues(req):
    timestamp = utc_now()
    updated = repository.validate(has_unmatched_picks)
    run_id = req.headers.get('x-validation-run-id', '')[:100]
    cloud.events.info('LeagueValidationCompleted', extra={
        'microsoft.custom_event.name': 'LeagueValidationCompleted',
        'updatedCount': updated, 'validationTimestamp': timestamp, 'workflowRunId': run_id,
    })
    logging.info('League validation completed with %d changes', updated)
    return json_response({'updatedCount': updated, 'timestamp': timestamp})


def extract_league_id(selection):
    if isinstance(selection, dict) and 'league' in selection:
        require_fields(selection, {'league', 'leagueId'} if 'leagueId' in selection else {'league'}, 'body')
        return clean_id(selection['leagueId'], 'leagueId') if 'leagueId' in selection else None
    require_fields(selection, {'leagueId'}, 'body')
    return clean_id(selection['leagueId'], 'leagueId')


def import_requested_league(selection, league_id):
    if 'league' in selection:
        return uploaded_snapshot(selection['league'], league_id)
    return import_sleeper_league(league_id)


def league_conflict():
    return error_response('conflict', 'A snapshot of this league is already saved; update or delete it first', 409)


# Request parsing and responses

def read_json(req):
    raw = req.get_body()
    if len(raw) > MAX_BODY_BYTES:
        raise ValidationError('body must be at most 2 MB')
    try:
        return json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_json_object)
    except (ValueError, UnicodeError, RecursionError):
        raise ValidationError('body must be valid JSON with unique keys and finite numbers') from None


def read_league_id(req):
    try:
        return str(UUID(req.route_params.get('league_id')))
    except (ValueError, AttributeError, TypeError):
        raise ValidationError('id must be a valid UUID') from None


def _reject_json_constant(_value):
    raise ValueError('Non-finite JSON number')


def _unique_json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('Duplicate JSON key')
        obj[key] = value
    return obj


def json_response(body, status=200, headers=None):
    return func.HttpResponse(json.dumps(body, allow_nan=False), status_code=status,
                             mimetype='application/json',
                             headers={'Cache-Control': 'no-store', **(headers or {})})


def error_response(code, message, status):
    return json_response({'error': {'code': code, 'message': message}}, status)
