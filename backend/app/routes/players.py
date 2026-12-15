"""Player endpoints."""

from __future__ import annotations

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from ..services.batting_analysis import aggregate_batting, player_batting_summary
from ..services.bowling_analysis import aggregate_bowling, player_bowling_summary
from ..services.data_store import load

router = APIRouter(prefix="/api/players", tags=["players"])


def clean_records(df):
    import pandas as pd
    if df is None or (hasattr(df, "empty") and df.empty):
        return []
    out = []
    for rec in df.to_dict(orient="records"):
        clean = {}
        for k, v in rec.items():
            if isinstance(v, float) and pd.isna(v):
                clean[k] = None
            else:
                clean[k] = v
        out.append(clean)
    return out


@router.get("")
def list_players(search: str = Query(None), limit: int = Query(50, ge=1, le=500)):
    players = load("players")
    if search and not players.empty and "name" in players.columns:
        players = players[players["name"].str.contains(search, case=False, na=False)]
    return {"count": len(players.head(limit)), "data": clean_records(players.head(limit))}


def _filter_player(df: pd.DataFrame, player_id: str, players_df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    if "player_id" in df.columns:
        sub = df[df["player_id"].astype(str) == str(player_id)]
        if not sub.empty:
            return sub
    if "player" in df.columns:
        sub = df[df["player"].astype(str) == str(player_id)]
        if not sub.empty:
            return sub
    if not players_df.empty and "provider_id" in players_df.columns and "name" in players_df.columns:
        row = players_df[players_df["provider_id"].astype(str) == str(player_id)]
        if not row.empty and "player" in df.columns:
            return df[df["player"] == row.iloc[0]["name"]]
    return df.iloc[0:0]


@router.get("/{player_id}/stats")
def player_stats(player_id: str):
    batting = load("batting")
    bowling = load("bowling")
    players = load("players")
    b_sub = _filter_player(batting, player_id, players)
    bw_sub = _filter_player(bowling, player_id, players)
    batting_summary = player_batting_summary(b_sub, b_sub["player"].iloc[0]) if (not b_sub.empty and "player" in b_sub.columns) else {}
    bowling_summary = player_bowling_summary(bw_sub, bw_sub["player"].iloc[0]) if (not bw_sub.empty and "player" in bw_sub.columns) else {}
    return {"player_id": player_id, "batting": batting_summary, "bowling": bowling_summary}


@router.get("/compare")
def compare_players(player1: str, player2: str):
    batting = load("batting")
    bowling = load("bowling")
    players = load("players")

    def stats_for(pid: str):
        b_sub = _filter_player(batting, pid, players)
        bw_sub = _filter_player(bowling, pid, players)
        bs = player_batting_summary(b_sub, b_sub["player"].iloc[0]) if (not b_sub.empty and "player" in b_sub.columns) else {}
        bws = player_bowling_summary(bw_sub, bw_sub["player"].iloc[0]) if (not bw_sub.empty and "player" in bw_sub.columns) else {}
        return {"batting": bs, "bowling": bws}

    return {"player1": stats_for(player1), "player2": stats_for(player2)}