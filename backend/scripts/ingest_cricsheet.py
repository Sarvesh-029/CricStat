"""Ingest Cricsheet IPL ball-by-ball JSON files into processed CSVs.

Usage (from backend/ directory):
    python -m scripts.ingest_cricsheet
    python -m scripts.ingest_cricsheet --raw-dir data/raw/cricsheet --limit 20

Reads all ``*.json`` match files in ``backend/data/raw/cricsheet/``, computes
accurate ball-by-ball batting, bowling, and innings statistics, and writes the
normalized CSVs under ``backend/data/processed/``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

# Make `app` importable when run as a script.
_BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_BACKEND_DIR))

import pandas as pd

from app.services.data_store import save
from app.utils.stats import bowling_economy, is_bowler_wicket

DEFAULT_RAW_DIR = _BACKEND_DIR / "data" / "raw" / "cricsheet"

BATTING_COLUMNS = [
    "player",
    "player_id",
    "match_id",
    "season",
    "innings_number",
    "batting_team",
    "bowling_team",
    "runs",
    "balls",
    "fours",
    "sixes",
    "dismissal",
    "not_out",
]

BOWLING_COLUMNS = [
    "player",
    "player_id",
    "match_id",
    "season",
    "innings_number",
    "batting_team",
    "bowling_team",
    "overs",
    "legal_balls",
    "maidens",
    "runs_conceded",
    "wickets",
    "economy",
]

MATCHES_COLUMNS = [
    "provider_id",
    "season",
    "name",
    "match_type",
    "status",
    "venue",
    "date",
    "team1",
    "team2",
    "winner",
    "toss_winner",
    "toss_decision",
    "player_of_match",
    "team1_score",
    "team2_score",
]

INNINGS_COLUMNS = [
    "match_id",
    "season",
    "innings_number",
    "batting_team",
    "bowling_team",
    "total_runs",
    "total_wickets",
    "total_balls",
    "total_overs",
    "extras",
]


def format_overs(legal_balls: int) -> str:
    """Format legal balls as standard cricket overs string (e.g. 22 -> '3.4')."""
    if legal_balls <= 0:
        return "0"
    whole = legal_balls // 6
    rem = legal_balls % 6
    return f"{whole}.{rem}" if rem else str(whole)


def extract_season(info: dict[str, Any]) -> str:
    """Extract normalized 4-digit IPL season string from Cricsheet match info."""
    dates = info.get("dates") or []
    if dates and isinstance(dates, list):
        first_date = str(dates[0]).strip()
        if len(first_date) >= 4 and first_date[:4].isdigit():
            return first_date[:4]
    raw_season = info.get("season")
    if raw_season is not None:
        s = str(raw_season).strip()
        if "/" in s:
            # e.g. "2007/08" -> "2008", "2020/21" -> "2020"
            parts = s.split("/")
            if parts[0].isdigit():
                return parts[0]
        return s
    return "Unknown"


def format_outcome_status(outcome: dict[str, Any]) -> str:
    """Build a human-readable match status string from Cricsheet outcome."""
    if not outcome:
        return "Completed"
    winner = outcome.get("winner")
    by = outcome.get("by") or {}
    if winner:
        if "runs" in by:
            return f"{winner} won by {by['runs']} runs"
        if "wickets" in by:
            return f"{winner} won by {by['wickets']} wickets"
        if outcome.get("method"):
            return f"{winner} won ({outcome['method']})"
        return f"{winner} won"
    if outcome.get("eliminator"):
        return f"{outcome['eliminator']} won (Super Over)"
    result = outcome.get("result")
    if result:
        return str(result).title()
    return "Completed"


def parse_match_json(
    data: dict[str, Any], match_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Parse a single Cricsheet match JSON dict into structured records.

    Returns:
        (match_row, batting_rows, bowling_rows, innings_rows, player_registry)
    """
    info = data.get("info") or {}
    registry: dict[str, str] = {}
    raw_people = (info.get("registry") or {}).get("people") or {}
    for pname, pid in raw_people.items():
        if pname and pid:
            registry[str(pname)] = str(pid)

    def get_pid(name: str) -> str:
        return registry.get(name, name)

    teams = info.get("teams") or []
    team1 = teams[0] if len(teams) > 0 else None
    team2 = teams[1] if len(teams) > 1 else None

    dates = info.get("dates") or []
    match_date = str(dates[0]) if dates else None
    season = extract_season(info)

    outcome = info.get("outcome") or {}
    winner = outcome.get("winner") or outcome.get("eliminator")
    status = format_outcome_status(outcome)

    toss = info.get("toss") or {}
    toss_winner = toss.get("winner")
    toss_decision = toss.get("decision")

    pom_list = info.get("player_of_match") or []
    player_of_match = ", ".join(str(p) for p in pom_list) if pom_list else None

    venue = info.get("venue")
    match_type = info.get("match_type") or "T20"
    match_name = f"{team1} vs {team2}" if team1 and team2 else match_id

    batting_rows: list[dict[str, Any]] = []
    bowling_rows: list[dict[str, Any]] = []
    innings_rows: list[dict[str, Any]] = []
    team_scores: dict[str, int] = {}

    innings_list = data.get("innings") or []
    reg_innings_num = 0

    for inn in innings_list:
        if not isinstance(inn, dict):
            continue
        # Exclude Super Over innings from career/season batting & bowling stats.
        if inn.get("super_over"):
            continue
        reg_innings_num += 1

        batting_team = inn.get("team")
        bowling_team = (
            team2 if batting_team == team1 else (team1 if batting_team == team2 else None)
        )

        total_runs = 0
        total_wickets = 0
        total_legal_balls = 0
        total_extras = 0

        # Track per-batter stats in order of appearance
        batter_stats: dict[str, dict[str, Any]] = {}
        # Track per-bowler stats in order of appearance
        bowler_stats: dict[str, dict[str, Any]] = {}

        def ensure_batter(name: str) -> dict[str, Any]:
            if name not in batter_stats:
                batter_stats[name] = {
                    "player": name,
                    "player_id": get_pid(name),
                    "match_id": match_id,
                    "season": season,
                    "innings_number": reg_innings_num,
                    "batting_team": batting_team,
                    "bowling_team": bowling_team,
                    "runs": 0,
                    "balls": 0,
                    "fours": 0,
                    "sixes": 0,
                    "dismissal": "not out",
                    "not_out": True,
                }
            return batter_stats[name]

        def ensure_bowler(name: str) -> dict[str, Any]:
            if name not in bowler_stats:
                bowler_stats[name] = {
                    "player": name,
                    "player_id": get_pid(name),
                    "match_id": match_id,
                    "season": season,
                    "innings_number": reg_innings_num,
                    "batting_team": batting_team,
                    "bowling_team": bowling_team,
                    "legal_balls": 0,
                    "maidens": 0,
                    "runs_conceded": 0,
                    "wickets": 0,
                }
            return bowler_stats[name]

        for over_obj in inn.get("overs") or []:
            deliveries = over_obj.get("deliveries") or []
            over_bowler_balls: dict[str, int] = {}
            over_bowler_runs: dict[str, int] = {}

            for dl in deliveries:
                batter_name = dl.get("batter")
                bowler_name = dl.get("bowler")
                runs_obj = dl.get("runs") or {}
                extras_obj = dl.get("extras") or {}

                batter_runs = int(runs_obj.get("batter") or 0)
                extras_runs = int(runs_obj.get("extras") or 0)
                delivery_total = int(runs_obj.get("total") or (batter_runs + extras_runs))
                non_boundary = bool(runs_obj.get("non_boundary", False))

                is_wide = "wides" in extras_obj
                is_noball = "noballs" in extras_obj
                is_legal = (not is_wide) and (not is_noball)

                wides_runs = int(extras_obj.get("wides") or 0)
                noball_runs = int(extras_obj.get("noballs") or 0)
                bowler_runs_this_ball = batter_runs + wides_runs + noball_runs

                total_runs += delivery_total
                total_extras += extras_runs
                if is_legal:
                    total_legal_balls += 1

                if batter_name:
                    b_rec = ensure_batter(batter_name)
                    b_rec["runs"] += batter_runs
                    if not is_wide:
                        b_rec["balls"] += 1
                    if batter_runs == 4 and not non_boundary:
                        b_rec["fours"] += 1
                    elif batter_runs == 6 and not non_boundary:
                        b_rec["sixes"] += 1

                if bowler_name:
                    bw_rec = ensure_bowler(bowler_name)
                    if is_legal:
                        bw_rec["legal_balls"] += 1
                        over_bowler_balls[bowler_name] = over_bowler_balls.get(bowler_name, 0) + 1
                    bw_rec["runs_conceded"] += bowler_runs_this_ball
                    over_bowler_runs[bowler_name] = (
                        over_bowler_runs.get(bowler_name, 0) + bowler_runs_this_ball
                    )

                for w in dl.get("wickets") or []:
                    total_wickets += 1
                    kind = str(w.get("kind") or "out").strip()
                    player_out = w.get("player_out")
                    if player_out:
                        out_rec = ensure_batter(str(player_out))
                        out_rec["dismissal"] = kind
                        out_rec["not_out"] = kind.lower() == "retired hurt"
                    if bowler_name and is_bowler_wicket(kind):
                        bowler_stats[bowler_name]["wickets"] += 1

            # Maiden over: 6 legal balls by the same bowler in this over with 0 runs conceded
            for b_name, balls_in_over in over_bowler_balls.items():
                if balls_in_over == 6 and over_bowler_runs.get(b_name, 0) == 0:
                    bowler_stats[b_name]["maidens"] += 1

        if batting_team and batting_team not in team_scores:
            team_scores[batting_team] = total_runs

        innings_rows.append(
            {
                "match_id": match_id,
                "season": season,
                "innings_number": reg_innings_num,
                "batting_team": batting_team,
                "bowling_team": bowling_team,
                "total_runs": total_runs,
                "total_wickets": total_wickets,
                "total_balls": total_legal_balls,
                "total_overs": format_overs(total_legal_balls),
                "extras": total_extras,
            }
        )

        batting_rows.extend(batter_stats.values())
        for bw in bowler_stats.values():
            lb = bw["legal_balls"]
            eco = bowling_economy(bw["runs_conceded"], lb)
            bw["overs"] = format_overs(lb)
            bw["economy"] = round(eco, 2) if eco is not None else None
            bowling_rows.append(bw)

    match_row = {
        "provider_id": match_id,
        "season": season,
        "name": match_name,
        "match_type": match_type,
        "status": status,
        "venue": venue,
        "date": match_date,
        "team1": team1,
        "team2": team2,
        "winner": winner,
        "toss_winner": toss_winner,
        "toss_decision": toss_decision,
        "player_of_match": player_of_match,
        "team1_score": team_scores.get(team1) if team1 else None,
        "team2_score": team_scores.get(team2) if team2 else None,
    }

    return match_row, batting_rows, bowling_rows, innings_rows, registry


def ingest_directory(raw_dir: Path, limit: Optional[int] = None) -> dict[str, int]:
    """Ingest all Cricsheet JSON files in ``raw_dir`` and save processed CSVs."""
    if not raw_dir.is_dir():
        raise FileNotFoundError(
            f"Cricsheet raw directory not found: {raw_dir}. "
            "Download https://cricsheet.org/downloads/ipl_json.zip and extract it there."
        )

    json_files = sorted(raw_dir.glob("*.json"))
    if limit is not None:
        json_files = json_files[:limit]

    seen_match_ids: set[str] = set()
    all_matches: list[dict[str, Any]] = []
    all_batting: list[dict[str, Any]] = []
    all_bowling: list[dict[str, Any]] = []
    all_innings: list[dict[str, Any]] = []
    player_map: dict[str, str] = {}  # player_id -> name
    venue_cities: dict[str, Optional[str]] = {}
    season_dates: dict[str, list[str]] = {}

    skipped_duplicates = 0
    failed_files = 0

    for fp in json_files:
        match_id = fp.stem
        if match_id in seen_match_ids:
            skipped_duplicates += 1
            continue

        try:
            with open(fp, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as exc:
            print(f"Warning: skipping unreadable JSON {fp.name}: {exc}")
            failed_files += 1
            continue

        if not isinstance(payload, dict) or "info" not in payload:
            print(f"Warning: skipping non-match JSON {fp.name}")
            failed_files += 1
            continue

        seen_match_ids.add(match_id)
        match_row, bat_rows, bowl_rows, inn_rows, registry = parse_match_json(payload, match_id)

        all_matches.append(match_row)
        all_batting.extend(bat_rows)
        all_bowling.extend(bowl_rows)
        all_innings.extend(inn_rows)

        info = payload.get("info") or {}
        venue = info.get("venue")
        if venue and venue not in venue_cities:
            venue_cities[str(venue)] = info.get("city")

        season = match_row["season"]
        if match_row["date"]:
            season_dates.setdefault(season, []).append(match_row["date"])
        else:
            season_dates.setdefault(season, [])

        for pname, pid in registry.items():
            player_map.setdefault(pid, pname)
        for r in bat_rows:
            player_map.setdefault(r["player_id"], r["player"])
        for r in bowl_rows:
            player_map.setdefault(r["player_id"], r["player"])

    matches_df = pd.DataFrame(all_matches, columns=MATCHES_COLUMNS)
    if not matches_df.empty:
        matches_df = matches_df.drop_duplicates(subset=["provider_id"]).sort_values(
            ["date", "provider_id"], na_position="last"
        ).reset_index(drop=True)

    batting_df = pd.DataFrame(all_batting, columns=BATTING_COLUMNS)
    bowling_df = pd.DataFrame(all_bowling, columns=BOWLING_COLUMNS)
    innings_df = pd.DataFrame(all_innings, columns=INNINGS_COLUMNS)

    players_rows = [
        {"provider_id": pid, "name": pname}
        for pid, pname in sorted(player_map.items(), key=lambda x: (x[1], x[0]))
    ]
    players_df = pd.DataFrame(players_rows, columns=["provider_id", "name"])

    team_names = sorted(
        {
            t
            for m in all_matches
            for t in (m.get("team1"), m.get("team2"))
            if t
        }
    )
    teams_df = pd.DataFrame(
        [{"provider_id": t, "name": t} for t in team_names],
        columns=["provider_id", "name"],
    )

    seasons_rows = []
    for s in sorted(season_dates.keys()):
        dates = sorted(season_dates[s])
        seasons_rows.append(
            {
                "provider_id": s,
                "name": s,
                "start_date": dates[0] if dates else None,
                "end_date": dates[-1] if dates else None,
                "year": int(s) if s.isdigit() else None,
            }
        )
    seasons_df = pd.DataFrame(
        seasons_rows, columns=["provider_id", "name", "start_date", "end_date", "year"]
    )

    venues_rows = [
        {"provider_id": v, "name": v, "city": venue_cities[v]}
        for v in sorted(venue_cities.keys())
    ]
    venues_df = pd.DataFrame(venues_rows, columns=["provider_id", "name", "city"])

    save("matches", matches_df)
    save("batting", batting_df)
    save("bowling", bowling_df)
    save("innings", innings_df)
    save("players", players_df)
    save("teams", teams_df)
    save("seasons", seasons_df)
    save("venues", venues_df)

    stats = {
        "files_scanned": len(json_files),
        "matches": len(matches_df),
        "batting_rows": len(batting_df),
        "bowling_rows": len(bowling_df),
        "innings_rows": len(innings_df),
        "players": len(players_df),
        "teams": len(teams_df),
        "seasons": len(seasons_df),
        "venues": len(venues_df),
        "skipped_duplicates": skipped_duplicates,
        "failed_files": failed_files,
    }
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Cricsheet IPL JSON files into CSVs.")
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help="Path to extracted Cricsheet JSON directory",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of JSON files to process",
    )
    args = parser.parse_args()

    stats = ingest_directory(args.raw_dir, limit=args.limit)
    print("Cricsheet ingestion complete:")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
