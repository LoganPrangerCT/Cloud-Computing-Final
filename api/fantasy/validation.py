"""Validate requests, uploaded league JSON, and normalized Sleeper picks."""
import unicodedata

from .rankings import SUPPORTED_SEASON, normalize_name

FLEX_POSITIONS = {'QB', 'RB', 'WR', 'TE'}
# Block 'ALL' and JS prototype keys to prevent frontend object-lookup collisions.
RESERVED_TEAM_NAMES = {
    'ALL', '__proto__', 'constructor', 'prototype', 'toString', 'valueOf',
    'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable', 'toLocaleString',
    '__defineGetter__', '__defineSetter__', '__lookupGetter__', '__lookupSetter__',
}


class ValidationError(ValueError):
    pass


def fail(message):
    raise ValidationError(message)


def require_fields(value, required, label):
    if not isinstance(value, dict):
        fail(f'{label} must be a JSON object')
    missing = required - value.keys()
    extra = value.keys() - required
    if missing:
        fail(f'{label} missing fields: {", ".join(sorted(missing))}')
    if extra:
        fail(f'{label} contains unknown or server-owned fields: {", ".join(sorted(extra))}')


def require_name(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        fail(f'{label} must be a nonempty string of at most {maximum} characters')
    if any(unicodedata.category(c) in ('Cc', 'Cs') for c in value):
        fail(f'{label} cannot contain control characters or invalid Unicode')
    return value.strip()


def require_int(value, label, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        fail(f'{label} must be an integer from 1 to {maximum}')
    return value


def validate_team_draft(body):
    require_fields(body, {'teamName', 'season', 'picks'}, 'body')
    team = require_name(body['teamName'], 'teamName', 100)
    if type(body['season']) is not int or body['season'] != SUPPORTED_SEASON:
        fail(f'season must be {SUPPORTED_SEASON}, the snapshot season')
    if not isinstance(body['picks'], list) or not 1 <= len(body['picks']) <= 30:
        fail('picks must contain 1 to 30 picks')
    picks, numbers, players = [], set(), set()
    for i, pick in enumerate(body['picks']):
        label = f'picks[{i}]'
        require_fields(pick, {'overallPick', 'round', 'playerName', 'position'}, label)
        number = require_int(pick['overallPick'], f'{label}.overallPick', 1000)
        rnd = require_int(pick['round'], f'{label}.round', 30)
        player = require_name(pick['playerName'], f'{label}.playerName', 120)
        position = pick['position']
        if not isinstance(position, str) or position not in ('QB', 'RB', 'WR', 'TE', 'K', 'D/ST'):
            fail(f'{label}.position must be QB, RB, WR, TE, K, or D/ST')
        normalized = normalize_name(player)
        if not normalized:
            fail(f'{label}.playerName must contain a player name')
        if number in numbers or normalized in players:
            fail(f'{label} duplicates an overall pick or normalized player name')
        numbers.add(number)
        players.add(normalized)
        picks.append(dict(overallPick=number, round=rnd, playerName=player, position=position))
    return dict(teamName=team, season=SUPPORTED_SEASON, picks=picks)


def _normalize_flex_positions(value, minimum=0):
    if (not isinstance(value, list) or not minimum <= len(value) <= 4
            or any(not isinstance(pos, str) or pos not in FLEX_POSITIONS for pos in value)):
        fail('Flex eligibility must contain only QB, RB, WR or TE')
    return value


def _normalize_format(value):
    if not isinstance(value, dict):
        fail('format must be a JSON object')
    result = {}
    for key in ('QB', 'RB', 'WR', 'TE', 'FLEX', 'flex'):
        if key in value:
            count = value[key]
            if type(count) is not int or not 0 <= count <= 10:
                fail(f'format.{key} must be an integer from 0 to 10')
            result[key] = count
    for key in ('flex_eligible', 'flexEligible'):
        if key in value:
            result[key] = _normalize_flex_positions(value[key])
    if 'flex_slots' in value:
        slots = value['flex_slots']
        if not isinstance(slots, list) or len(slots) != result.get('FLEX', result.get('flex', 1)):
            fail('format.flex_slots must match the flex starter count')
        result['flex_slots'] = [_normalize_flex_positions(slot, minimum=1) for slot in slots]
    return result


def _normalize_roster_player(player):
    if not isinstance(player, dict):
        fail('Each roster player must be an object')
    club = '' if player.get('team') is None else player.get('team')
    if not isinstance(club, str) or len(club) > 12:
        fail('Player team must be text of at most 12 characters')
    return {
        'name': require_name(player.get('name'), 'player name', 80),
        'position': require_name(player.get('position'), 'player position', 12).upper(),
        'team': club,
    }


def uploaded_snapshot(value, sleeper_id=None):
    """Normalize dashboard league JSON for Table Storage and batch validation."""
    if isinstance(value, list):
        value = {'teams': value}
    if not isinstance(value, dict):
        fail('league must be an object or team array')
    label = require_name(value.get('league') or 'League', 'league name', 120)
    teams = value.get('teams')
    if not isinstance(teams, list) or not 1 <= len(teams) <= 32:
        fail('league must contain 1 to 32 teams')
    settings = value.get('format')
    league = {'league': label, 'format': _normalize_format({} if settings is None else settings), 'teams': []}
    drafts, names, board_numbers = [], set(), set()
    for entry in teams:
        if not isinstance(entry, dict):
            fail('Each team must be an object')
        team_name = require_name(entry.get('team_name'), 'team name', 80)
        if team_name in names or team_name in RESERVED_TEAM_NAMES:
            fail('Team names must be unique and cannot use reserved names')
        names.add(team_name)
        roster = entry.get('roster')
        if not isinstance(roster, list) or len(roster) > 120:
            fail('Each team needs a roster array of at most 120 players')
        team = {
            'team_name': team_name,
            'owner': require_name(entry.get('owner') or team_name, 'owner', 80),
            'roster': [_normalize_roster_player(p) for p in roster],
        }
        if 'rosterId' in entry:
            team['rosterId'] = require_int(entry['rosterId'], 'rosterId', 1000)
        if 'picks' in entry:
            season = entry.get('season', value.get('season'))
            if season == str(SUPPORTED_SEASON):
                season = int(season)
            draft = validate_team_draft({'teamName': team_name, 'season': season, 'picks': entry['picks']})
            numbers = {pick['overallPick'] for pick in draft['picks']}
            if board_numbers & numbers:
                fail('Overall pick numbers must be unique across the league')
            board_numbers.update(numbers)
            drafts.append(draft)
            team.update(season=draft['season'], picks=draft['picks'])
        league['teams'].append(team)
    return {'leagueName': label, 'league': league, 'teams': drafts,
            **({'leagueId': sleeper_id} if sleeper_id else {})}
