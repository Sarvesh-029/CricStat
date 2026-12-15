"""Tests for Cricsheet ingestion, cricket statistics, CSV store, and API routes."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import data_store
from scripts.ingest_cricsheet import extract_season, ingest_directory, parse_match_json


def _sample_match_json() -> dict:
    """Build a realistic Cricsheet match JSON covering wides, noballs, byes, legbyes,
    run outs, retired hurt, maidens, and super overs."""
    return {
        "meta": {"data_version": "1.1.0"},
        "info": {
            "city": "Bengaluru",
            "dates": ["2020-09-28"],
            "match_type": "T20",
            "outcome": {"winner": "Team A", "by": {"runs": 10}},
            "player_of_match": ["Batter One"],
            "registry": {
                "people": {
                    "Batter One": "pid_b1",
                    "Batter Two": "pid_b2",
                    "Batter Three": "pid_b3",
                    "Bowler One": "pid_bw1",
                    "Bowler Two": "pid_bw2",
                }
            },
            "season": "2020/21",
            "teams": ["Team A", "Team B"],
            "toss": {"decision": "bat", "winner": "Team A"},
            "venue": "M Chinnaswamy Stadium",
        },
        "innings": [
            {
                "team": "Team A",
                "overs": [
                    {
                        "over": 0,
                        "deliveries": [
                            # 4 runs (boundary)
                            {
                                "batter": "Batter One",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Two",
                                "runs": {"batter": 4, "extras": 0, "total": 4},
                            },
                            # Wide ball (1 wide, does NOT count as ball faced or legal ball)
                            {
                                "batter": "Batter One",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Two",
                                "extras": {"wides": 1},
                                "runs": {"batter": 0, "extras": 1, "total": 1},
                            },
                            # 6 runs
                            {
                                "batter": "Batter One",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Two",
                                "runs": {"batter": 6, "extras": 0, "total": 6},
                            },
                            # No-ball + 1 batter run (counts as ball faced, NOT legal ball; bowler concedes 2)
                            {
                                "batter": "Batter One",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Two",
                                "extras": {"noballs": 1},
                                "runs": {"batter": 1, "extras": 1, "total": 2},
                            },
                            # Leg-bye 2 (counts as ball faced & legal ball; NOT batter runs; NOT bowler runs)
                            {
                                "batter": "Batter Two",
                                "bowler": "Bowler One",
                                "non_striker": "Batter One",
                                "extras": {"legbyes": 2},
                                "runs": {"batter": 0, "extras": 2, "total": 2},
                            },
                            # Run out of non-striker Batter One (NOT credited to bowler)
                            {
                                "batter": "Batter Two",
                                "bowler": "Bowler One",
                                "non_striker": "Batter One",
                                "runs": {"batter": 0, "extras": 0, "total": 0},
                                "wickets": [{"kind": "run out", "player_out": "Batter One"}],
                            },
                            # Retired hurt Batter Three (not_out = True)
                            {
                                "batter": "Batter Three",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Two",
                                "runs": {"batter": 0, "extras": 0, "total": 0},
                                "wickets": [{"kind": "retired hurt", "player_out": "Batter Three"}],
                            },
                            # Bowled Batter Two (credited to bowler)
                            {
                                "batter": "Batter Two",
                                "bowler": "Bowler One",
                                "non_striker": "Batter Three",
                                "runs": {"batter": 0, "extras": 0, "total": 0},
                                "wickets": [{"kind": "bowled", "player_out": "Batter Two"}],
                            },
                        ],
                    },
                    {
                        # Maiden over by Bowler Two: 6 legal balls, 1 bye (byes do NOT break maiden)
                        "over": 1,
                        "deliveries": [
                            {"batter": "Batter Three", "bowler": "Bowler Two", "runs": {"batter": 0, "extras": 0, "total": 0}},
                            {"batter": "Batter Three", "bowler": "Bowler Two", "runs": {"batter": 0, "extras": 0, "total": 0}},
                            {"batter": "Batter Three", "bowler": "Bowler Two", "extras": {"byes": 1}, "runs": {"batter": 0, "extras": 1, "total": 1}},
                            {"batter": "Batter Three", "bowler": "Bowler Two", "runs": {"batter": 0, "extras": 0, "total": 0}},
                            {"batter": "Batter Three", "bowler": "Bowler Two", "runs": {"batter": 0, "extras": 0, "total": 0}},
                            {"batter": "Batter Three", "bowler": "Bowler Two", "runs": {"batter": 0, "extras": 0, "total": 0}},
                        ],
                    },
                ],
            },
            {
                # Super over innings should be excluded from regular batting/bowling stats
                "team": "Team A",
                "super_over": True,
                "overs": [
                    {
                        "over": 0,
                        "deliveries": [
                            {"batter": "Batter One", "bowler": "Bowler Two", "runs": {"batter": 6, "extras": 0, "total": 6}},
                        ],
                    }
                ],
            },
        ],
    }


def test_json_parsing_and_match_extraction():
    match_row, bat_rows, bowl_rows, inn_rows, registry = parse_match_json(_sample_match_json(), "999999")
    assert match_row["provider_id"] == "999999"
    assert match_row["season"] == "2020"
    assert match_row["team1"] == "Team A"
    assert match_row["team2"] == "Team B"
    assert match_row["winner"] == "Team A"
    assert match_row["venue"] == "M Chinnaswamy Stadium"
    assert match_row["date"] == "2020-09-28"
    assert match_row["team1_score"] == 16
    assert len(inn_rows) == 1  # super over excluded
    assert inn_rows[0]["total_runs"] == 16
    assert inn_rows[0]["extras"] == 5


def test_season_extraction():
    assert extract_season({"dates": ["2008-04-18"], "season": "2007/08"}) == "2008"
    assert extract_season({"dates": ["2020-09-19"], "season": "2020/21"}) == "2020"
    assert extract_season({"season": 2016}) == "2016"
    assert extract_season({"season": "2009/10"}) == "2009"


def test_batting_statistics_and_player_identification():
    _, bat_rows, _, _, _ = parse_match_json(_sample_match_json(), "999999")
    by_player = {r["player"]: r for r in bat_rows}

    # Batter One: 4 + 6 + 1 = 11 runs, 3 balls (wide excluded, noball included), 1 four, 1 six, run out
    b1 = by_player["Batter One"]
    assert b1["player_id"] == "pid_b1"
    assert b1["runs"] == 11
    assert b1["balls"] == 3
    assert b1["fours"] == 1
    assert b1["sixes"] == 1
    assert b1["dismissal"] == "run out"
    assert b1["not_out"] is False

    # Batter Two: 0 runs, 3 balls (legbye + 2 dots), bowled
    b2 = by_player["Batter Two"]
    assert b2["runs"] == 0
    assert b2["balls"] == 3
    assert b2["dismissal"] == "bowled"
    assert b2["not_out"] is False

    # Batter Three: retired hurt => not_out is True
    b3 = by_player["Batter Three"]
    assert b3["dismissal"] == "retired hurt"
    assert b3["not_out"] is True


def test_bowling_statistics_and_maiden_rules():
    _, _, bowl_rows, _, _ = parse_match_json(_sample_match_json(), "999999")
    by_bowler = {r["player"]: r for r in bowl_rows}

    # Bowler One: 6 legal balls (wide & noball excluded), 13 runs (4 + 1w + 6 + 1nb + 1bat; legbye excluded), 1 wicket (bowled; run out & retired hurt excluded)
    bw1 = by_bowler["Bowler One"]
    assert bw1["player_id"] == "pid_bw1"
    assert bw1["legal_balls"] == 6
    assert bw1["overs"] == "1"
    assert bw1["runs_conceded"] == 13
    assert bw1["wickets"] == 1
    assert bw1["maidens"] == 0
    assert bw1["economy"] == 13.0

    # Bowler Two: 6 legal balls, 0 runs conceded (bye does not count), 1 maiden
    bw2 = by_bowler["Bowler Two"]
    assert bw2["legal_balls"] == 6
    assert bw2["runs_conceded"] == 0
    assert bw2["maidens"] == 1
    assert bw2["economy"] == 0.0


def test_duplicate_match_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw_dir = tmp_path / "raw"
    proc_dir = tmp_path / "processed"
    raw_dir.mkdir()
    monkeypatch.setattr(data_store, "PROCESSED_DIR", str(proc_dir))
    data_store.reload()

    sample = _sample_match_json()
    (raw_dir / "1001.json").write_text(json.dumps(sample), encoding="utf-8")
    # Write a second file with identical match_id? No, stem is unique, so test DataFrame dedup + repeated ingestion
    stats = ingest_directory(raw_dir)
    assert stats["matches"] == 1
    # Re-ingesting overwrites cleanly without duplicating rows
    stats2 = ingest_directory(raw_dir)
    assert stats2["matches"] == 1
    assert len(data_store.load("matches")) == 1


def test_empty_csv_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    proc_dir = tmp_path / "empty_processed"
    proc_dir.mkdir()
    # Create 0-byte CSV and header-only CSV
    (proc_dir / "matches.csv").write_text("", encoding="utf-8")
    (proc_dir / "batting.csv").write_text("player,player_id,runs\n", encoding="utf-8")
    monkeypatch.setattr(data_store, "PROCESSED_DIR", str(proc_dir))
    data_store.reload()

    assert data_store.load("matches").empty
    assert data_store.load("batting").empty
    assert data_store.load("nonexistent").empty

    client = TestClient(app)
    r = client.get("/api/dashboard/overview")
    assert r.status_code == 200
    assert r.json()["data_available"] is False


def test_all_time_and_season_leaderboards_and_endpoints():
    """Verify real ingested CSV data across all API endpoints."""
    data_store.reload()
    client = TestClient(app)

    # Health
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["data_source"] == "csv"

    # Dashboard
    ov = client.get("/api/dashboard/overview").json()
    assert ov["data_available"] is True
    assert ov["matches_played"] > 1000
    assert ov["seasons_covered"] >= 18
    assert ov["top_run_scorer"]["runs"] > 5000

    tr = client.get("/api/dashboard/trends")
    assert tr.status_code == 200
    assert len(tr.json()["season_runs"]) >= 18

    # All-time leaderboards (including highest_score & batting_average)
    for metric in ("runs", "highest_score", "batting_average", "strike_rate", "sixes"):
        resp = client.get(f"/api/leaderboards/all-time/batting?metric={metric}&limit=10")
        assert resp.status_code == 200
        assert resp.json()["count"] == 10

    for metric in ("wickets", "economy", "bowling_average", "maidens"):
        resp = client.get(f"/api/leaderboards/all-time/bowling?metric={metric}&limit=10")
        assert resp.status_code == 200
        assert resp.json()["count"] == 10

    # Season-wise leaderboards
    sb = client.get("/api/leaderboards/season/2016/batting?metric=runs&limit=5")
    assert sb.status_code == 200
    assert sb.json()["count"] == 5
    assert sb.json()["data"][0]["player"] == "V Kohli"
    assert sb.json()["data"][0]["runs"] == 973

    sw = client.get("/api/leaderboards/season/2016/bowling?metric=wickets&limit=5")
    assert sw.status_code == 200
    assert sw.json()["count"] == 5

    # Players
    pl = client.get("/api/players?search=V Kohli&limit=5")
    assert pl.status_code == 200
    assert pl.json()["count"] >= 1
    pid = pl.json()["data"][0]["provider_id"]
    ps = client.get(f"/api/players/{pid}/stats")
    assert ps.status_code == 200
    assert ps.json()["batting"]["runs"] > 5000

    # Player comparison
    cmp_p = client.get("/api/players/compare?player1=V Kohli&player2=RG Sharma")
    assert cmp_p.status_code == 200
    assert cmp_p.json()["player1"]["batting"]["runs"] > 5000
    assert cmp_p.json()["player2"]["batting"]["runs"] > 5000

    # Matches, Teams, Seasons, Venues
    matches_resp = client.get("/api/matches?season=2016&limit=5")
    assert matches_resp.status_code == 200
    mid = matches_resp.json()["data"][0]["provider_id"]
    assert client.get(f"/api/matches/{mid}").status_code == 200

    teams_resp = client.get("/api/teams")
    assert teams_resp.status_code == 200
    assert client.get("/api/teams/Mumbai Indians/stats").status_code == 200
    assert client.get("/api/teams/compare?team1=Mumbai Indians&team2=Chennai Super Kings").status_code == 200

    assert client.get("/api/seasons").status_code == 200
    assert client.get("/api/seasons/2016/stats").status_code == 200
    assert client.get("/api/seasons/compare?season1=2016&season2=2023").status_code == 200

    venues_resp = client.get("/api/venues")
    assert venues_resp.status_code == 200
    vname = venues_resp.json()["data"][0]["name"]
    assert client.get(f"/api/venues/{vname}/stats").status_code == 200
