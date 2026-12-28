import asyncio
import os

import aiohttp
import pandas as pd
import plotly.express as px
import streamlit as st

# --- 1. PAGE CONFIGURATION ---
st.set_page_config(
    page_title="Recent Form Hub (Last N GWs)",
    page_icon="📊",
    layout="wide",
)

st.title("📊 Recent Form Hub")
st.markdown(
    "Analyze **per-player shot volume, inside-vs-outside-the-box attempts**, "
    "and team form based on **each team's last N completed matches** via PitchAPI."
)

# --- 2. SIDEBAR CONFIG ---
CURRENT_SEASON_START = 2026
API_BASE = "https://api.pitchapi.dev/v1"

env_key = os.getenv("PITCHAPI_API_KEY", "")
api_key = st.sidebar.text_input(
    "PitchAPI Key (X-API-KEY)",
    value=env_key,
    type="password",
    help="Set PITCHAPI_API_KEY in your environment or paste your pk_live_ key here.",
)

selected_season = st.sidebar.selectbox(
    "Select Season",
    options=[2026, 2025, 2024, 2023],
    format_func=lambda x: f"{x}/{x + 1}",
    index=0,
)
gw_window = st.sidebar.slider(
    "Recent Match Window",
    min_value=3,
    max_value=10,
    value=5,
    help="Filters matches to each team's last N completed Premier League games.",
)
league_id_override = st.sidebar.text_input(
    "Optional League ID Override",
    value="",
    placeholder="Auto-detect Premier League",
)


# --- HELPERS ---
def run_async(coro):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        new_loop = asyncio.new_event_loop()
        try:
            return new_loop.run_until_complete(coro)
        finally:
            new_loop.close()
    return asyncio.run(coro)


def classify_shot_zone(x: float, y: float) -> str:
    """Classifies normalized X (0..1) and Y (0..1) on a 105x68 pitch."""
    if x >= 0.94 and 0.37 <= y <= 0.63:
        return "Six-Yard Box"
    if x >= 0.83 and 0.21 <= y <= 0.79:
        return "Penalty Area"
    return "Outside Box"


def _unwrap_data(payload: dict):
    if not isinstance(payload, dict):
        return None
    if payload.get("error"):
        return None
    return payload.get("data")


def _extract_shots_list(shots_data) -> list[dict]:
    """Handles PitchAPI's data.periods[].shots envelope defensively."""
    if isinstance(shots_data, list):
        return [s for s in shots_data if isinstance(s, dict)]
    if not isinstance(shots_data, dict):
        return []
    if isinstance(shots_data.get("shots"), list):
        return [s for s in shots_data["shots"] if isinstance(s, dict)]

    out = []
    for period in shots_data.get("periods") or []:
        if isinstance(period, dict) and isinstance(period.get("shots"), list):
            out.extend(s for s in period["shots"] if isinstance(s, dict))
    return out


async def fetch_json(
    session: aiohttp.ClientSession,
    path: str,
    headers: dict,
    sem: asyncio.Semaphore,
    params: dict | None = None,
):
    url = f"{API_BASE}{path}"
    async with sem:
        async with session.get(url, headers=headers, params=params) as resp:
            try:
                body = await resp.json()
            except Exception:
                body = None
            return resp.status, body


async def resolve_premier_league_id(
    session: aiohttp.ClientSession, headers: dict, sem: asyncio.Semaphore
) -> str | None:
    status, body = await fetch_json(session, "/leagues", headers, sem)
    if status != 200:
        return None
    data = _unwrap_data(body)
    leagues = data.get("leagues") if isinstance(data, dict) else data
    if not isinstance(leagues, list):
        return None

    for lg in leagues:
        if not isinstance(lg, dict):
            continue
        name = str(lg.get("name") or "").strip().lower()
        country = str(lg.get("country") or "").strip().lower()
        country_code = str(lg.get("country_code") or "").strip().upper()
        if name == "premier league" and (
            country in {"england", "united kingdom"} or country_code in {"ENG", "GB"}
        ):
            return str(lg.get("id"))
    return None


async def fetch_recent_pitchapi_data(
    api_key_val: str,
    season_year: int,
    recent_matches_count: int = 5,
    override_league_id: str = "",
):
    if not api_key_val.strip():
        return {"_error": "Missing PitchAPI key. Enter it in the sidebar or PITCHAPI_API_KEY."}

    headers = {
        "X-API-KEY": api_key_val.strip(),
        "Accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=25, connect=8, sock_read=15)
    connector = aiohttp.TCPConnector(limit=8)
    sem = asyncio.Semaphore(6)

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        league_id = override_league_id.strip() or await resolve_premier_league_id(
            session, headers, sem
        )
        if not league_id:
            return {
                "_error": "Could not auto-detect Premier League ID from /v1/leagues. Enter it in the sidebar."
            }

        season_str = f"{season_year}/{season_year + 1}"
        status, body = await fetch_json(
            session,
            f"/leagues/{league_id}/matches",
            headers,
            sem,
            params={"season": season_str, "status": "played"},
        )
        if status != 200:
            return {"_error": f"PitchAPI matches request failed (HTTP {status})."}

        data = _unwrap_data(body)
        matches_raw = data.get("matches") if isinstance(data, dict) else data
        if not isinstance(matches_raw, list) or not matches_raw:
            return {"_error": f"No played matches returned for {season_str}."}

        fixtures = []
        for m in matches_raw:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            home_obj = m.get("home_team") or m.get("home") or {}
            away_obj = m.get("away_team") or m.get("away") or {}
            home_name = home_obj.get("name") if isinstance(home_obj, dict) else str(home_obj)
            away_name = away_obj.get("name") if isinstance(away_obj, dict) else str(away_obj)
            if not home_name or not away_name:
                continue
            fixtures.append({
                "id": str(m["id"]),
                "datetime": m.get("time_utc") or m.get("date"),
                "home_team": home_name,
                "away_team": away_name,
                "home_goals": float(m.get("score_home") or 0),
                "away_goals": float(m.get("score_away") or 0),
            })

        if not fixtures:
            return {"_error": "Could not parse team names from match fixtures."}

        df_fix = pd.DataFrame(fixtures)
        df_fix["datetime"] = pd.to_datetime(df_fix["datetime"], errors="coerce")
        df_fix = df_fix.sort_values("datetime")

        all_teams = set(df_fix["home_team"]).union(set(df_fix["away_team"]))
        recent_match_ids = set()
        team_last_n_ids = {}

        for team in all_teams:
            tm = df_fix[
                (df_fix["home_team"] == team) | (df_fix["away_team"] == team)
            ].tail(recent_matches_count)
            ids = tm["id"].tolist()
            team_last_n_ids[team] = ids
            recent_match_ids.update(ids)

        match_lookup = df_fix.set_index("id").to_dict("index")
        ordered_ids = sorted(recent_match_ids)

        shot_tasks = [
            fetch_json(session, f"/matches/{mid}/shots", headers, sem)
            for mid in ordered_ids
        ]
        shot_results = await asyncio.gather(*shot_tasks, return_exceptions=True)

        shot_rows = []
        player_agg = {}

        for mid, res in zip(ordered_ids, shot_results):
            if isinstance(res, Exception) or not isinstance(res, tuple):
                continue
            m_status, m_body = res
            if m_status != 200:
                continue

            shots = _extract_shots_list(_unwrap_data(m_body))
            meta = match_lookup.get(mid, {})

            for s in shots:
                player_obj = s.get("player") if isinstance(s.get("player"), dict) else {}
                team_obj = s.get("team") if isinstance(s.get("team"), dict) else {}

                pid = str(s.get("player_id") or player_obj.get("id") or "")
                pname = str(s.get("player_name") or player_obj.get("name") or "Unknown")
                tname = str(s.get("team_name") or team_obj.get("name") or "")

                raw_x = float(s.get("x") or 0.0)
                raw_y = float(s.get("y") or 0.0)
                norm_x = round(raw_x / 105.0, 4)
                norm_y = round(raw_y / 68.0, 4)
                zone = classify_shot_zone(norm_x, norm_y)
                in_box = zone != "Outside Box"

                xg = float(s.get("xg") or s.get("expected_goals") or 0.0)
                event_type = str(s.get("outcome") or s.get("event_type") or s.get("result") or "")
                is_goal = event_type.lower() == "goal"

                shot_rows.append({
                    "shot_id": str(s.get("id") or ""),
                    "match_id": mid,
                    "player_id": pid,
                    "player_name": pname,
                    "team": tname,
                    "X": norm_x,
                    "Y": norm_y,
                    "zone": zone,
                    "in_box": in_box,
                    "xG": xg,
                    "result": "Goal" if is_goal else (event_type or "Shot"),
                    "minute": s.get("minute") or 0,
                    "date": str(meta.get("datetime") or "")[:10],
                })

                key = pid or pname
                entry = player_agg.setdefault(
                    key,
                    {
                        "player_id": pid,
                        "player_name": pname,
                        "team": tname,
                        "matches_with_shots": set(),
                        "shots": 0,
                        "shots_in_box": 0,
                        "shots_outside_box": 0,
                        "goals": 0,
                        "xG": 0.0,
                    },
                )
                if tname and not entry["team"]:
                    entry["team"] = tname
                entry["matches_with_shots"].add(mid)
                entry["shots"] += 1
                entry["shots_in_box"] += int(in_box)
                entry["shots_outside_box"] += int(not in_box)
                entry["goals"] += int(is_goal)
                entry["xG"] += xg

        players_rows = []
        for row in player_agg.values():
            players_rows.append({
                "player_id": row["player_id"],
                "player_name": row["player_name"],
                "team": row["team"],
                "matches_with_shots": len(row["matches_with_shots"]),
                "shots": row["shots"],
                "shots_in_box": row["shots_in_box"],
                "shots_outside_box": row["shots_outside_box"],
                "in_box_pct": round(100.0 * row["shots_in_box"] / row["shots"], 1)
                if row["shots"]
                else 0.0,
                "goals": row["goals"],
                "xG": round(row["xG"], 2),
            })

        return {
            "players_df": pd.DataFrame(players_rows),
            "shots_df": pd.DataFrame(shot_rows),
            "fixtures_df": df_fix[df_fix["id"].isin(recent_match_ids)],
            "team_last_n_ids": team_last_n_ids,
        }


@st.cache_data(ttl=1800, show_spinner=False)
def load_data(key: str, season: int, window: int, league_override: str):
    return run_async(
        fetch_recent_pitchapi_data(key, season, window, league_override)
    )


data = load_data(api_key, selected_season, gw_window, league_id_override)

if "_error" in data:
    st.warning(data["_error"])
    st.stop()

df_players = data["players_df"]
df_shots = data["shots_df"]

tab1, tab2, tab3 = st.tabs([
    "🎯 Shots In Box Leaderboard",
    "🗺️ Player Shot Map",
    "📋 Recent Team Matches",
])

with tab1:
    if df_players.empty:
        st.info("No shot data returned for this window.")
    else:
        search = st.text_input("Filter player (e.g. Haaland)", "")
        view = df_players.copy()
        if search.strip():
            view = view[
                view["player_name"].str.contains(search.strip(), case=False, na=False)
            ]
        view = view.sort_values(["shots_in_box", "shots"], ascending=False)
        st.dataframe(view, use_container_width=True, hide_index=True)

with tab2:
    if df_shots.empty:
        st.info("No shots available to plot.")
    else:
        player_names = sorted(df_shots["player_name"].dropna().unique().tolist())
        default_idx = next(
            (i for i, n in enumerate(player_names) if "haaland" in n.lower()), 0
        )
        chosen = st.selectbox("Select Player", player_names, index=default_idx)
        p_shots = df_shots[df_shots["player_name"] == chosen]

        c1, c2, c3 = st.columns(3)
        c1.metric("Shots in Box", int(p_shots["in_box"].sum()))
        c2.metric("Shots Outside Box", int((~p_shots["in_box"]).sum()))
        c3.metric("Total Shots", len(p_shots))

        fig = px.scatter(
            p_shots,
            x="X",
            y="Y",
            color="zone",
            size="xG",
            hover_data=["date", "result", "minute", "xG"],
            title=f"{chosen} — Last {gw_window} Team Matches Shot Locations",
        )
        fig.update_xaxes(range=[0.5, 1.05])
        fig.update_yaxes(range=[0, 1])
        st.plotly_chart(fig, use_container_width=True)

with tab3:
    st.dataframe(
        data["fixtures_df"].sort_values("datetime", ascending=False),
        use_container_width=True,
        hide_index=True,
    )
