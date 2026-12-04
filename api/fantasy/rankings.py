"""Rankings matching for saved draft coverage validation."""
import csv
import re
from pathlib import Path
from rapidfuzz import fuzz, process

FUZZ_THRESHOLD = 85
SUPPORTED_SEASON = 2026
RANKINGS_PATH = Path(__file__).resolve().parent / 'data' / 'rankings.csv'


def normalize_name(name: str) -> str:
    n = name.lower().replace("'", "").replace(".", "").replace("-", " ")
    n = re.sub(r"\s+(jr|sr|ii|iii|iv|v)\s*$", "", n)
    n = re.sub(r"\s+", " ", n).strip()
    return n


def load_rankings(path: Path):
    text = path.read_text(encoding="utf-8").splitlines()
    reader = csv.DictReader(text)
    required = {"Rank", "Name", "Team", "Position"}
    missing = required - set(reader.fieldnames or [])
    if missing:
        raise SystemExit(
            f"Rankings file {path} is missing columns: {sorted(missing)}. "
            f"Found: {reader.fieldnames}. Rankings could not be loaded.")
    rank_by_norm = {}
    for r in reader:
        norm = normalize_name(r["Name"])
        # A shared name cannot identify one ranked player reliably.
        rank_by_norm[norm] = r if norm not in rank_by_norm else None
    return rank_by_norm


def match_player(draft_name, draft_pos, rank_by_norm):
    if draft_pos in ("K", "D/ST"):
        return None, "special-teams"
    norm = normalize_name(draft_name)
    if norm in rank_by_norm:
        row = rank_by_norm[norm]
        return row, "exact" if row else "ambiguous"
    best = process.extractOne(norm, rank_by_norm.keys(), scorer=fuzz.ratio)
    if best and best[1] >= FUZZ_THRESHOLD:
        row = rank_by_norm[best[0]]
        return row, f"fuzzy:{best[1]}" if row else "ambiguous"
    return None, "unranked"


_RANKS = load_rankings(RANKINGS_PATH)


def has_unmatched_pick(picks):
    for pick in picks:
        row, method = match_player(pick['playerName'], pick['position'], _RANKS)
        if row is None and method != 'special-teams':
            return True
    return False
