import asyncio
import json

import aiohttp
from bs4 import BeautifulSoup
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
    "Analyze underlying player metrics, shot maps, and team stats strictly"
    " based on **each team's last N completed matches**."
)

# --- 2. SEASON SELECTOR & SLIDER ---
selected_season = st.sidebar.selectbox(
    "Select Season",
    options=[2026, 2025, 2024, 2023],
    format_func=lambda x: f"{x}/{x+1-2000}",
    index=0,
)
gw_window = st.sidebar.slider(
    "Recent Match Window",
    min_value=3,
    max_value=10,
    value=5,
    help=(
        "Filters player stats, shot maps, and team stats to only include data"
        " from each team's last N matches."
    ),
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


# --- HELPER FUNCTIONS ---
def map_position_category(raw_pos):
    if not isinstance(raw_pos, str):
        return ["Other"]
    categories = set()
    if "D" in raw_pos:
        categories.add("Defense")
    if "M" in raw_pos:
        categories.add("Midfield")
    if "F" in raw_pos:
        categories.add("Forward")
    if "GK" in raw_pos:
        categories.add("Goalkeeper")
    return list(categories) if categories else ["Other"]


def classify_shot_zone(x, y):
    """Classifies normalized X (0 to 1) and Y (0 to 1) coordinates into zones."""
    if x >= 0.94 and 0.37 <= y <= 0.63:
        return "Six-Yard Box"
    elif x >= 0.83 and 0.21 <= y <= 0.79:
        return "Penalty Area"
    else:
        return "Outside Box"


def extract_next_data(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return {}
    return json.loads(script.string).get("props", {}).get("pageProps", {})


async def fetch_html(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, headers=HEADERS, timeout=20) as resp:
        resp.raise_for_status()
        return await resp.text()


# --- ASYNC FETCHERS ---
async def fetch_recent_league_data_with_shots(
    season_year, recent_matches_count=5
):
    season_str = f"{season_year}/{season_year + 1}"
    league_url = (
        "https://www.fotmob.com/leagues/47/overview/premier-league"
        f"?season={season_str.replace('/', '%2F')}"
    )

    connector = aiohttp.TCPConnector(limit=8)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Fetch league fixtures
        league_html = await fetch_html(session, league_url)
        page_props = extract_next_data(league_html)
        matches_raw = page_props.get("fixtures", {}).get(
            "allMatches", []
        ) or page_props.get("matches", {}).get("allMatches", [])

        finished = []
        for m in matches_raw:
            if m.get("status", {}).get("finished"):
                finished.append({
                    "id": str(m["id"]),
                    "pageUrl": f"https://www.fotmob.com{m['pageUrl']}",
                    "datetime": m.get("status", {}).get("utcTime"),
                    "home_team": m["home"]["name"],
                    "away_team": m["away"]["name"],
                })

        if not finished:
            return None

        df_fixtures = pd.DataFrame(finished)
        df_fixtures["datetime"] = pd.to_datetime(df_fixtures["datetime"])
        df_fixtures = df_fixtures.sort_values("datetime")

        # 2. Identify only the last N finished matches per team
        all_teams = set(df_fixtures["home_team"]).union(
            set(df_fixtures["away_team"])
        )
        recent_match_urls = {}
        team_last_n_ids = {}

        for team in all_teams:
            tm = df_fixtures[
                (df_fixtures["home_team"] == team)
                | (df_fixtures["away_team"] == team)
            ].tail(recent_matches_count)
            team_last_n_ids[team] = tm["id"].tolist()
            for _, r in tm.iterrows():
                recent_match_urls[r["id"]] = r["pageUrl"]

        # 3. Fetch those recent match pages concurrently
        match_ids = list(recent_match_urls.keys())
        html_tasks = [
            fetch_html(session, recent_match_urls[mid]) for mid in match_ids
        ]
        html_results = await asyncio.gather(*html_tasks, return_exceptions=True)

        match_records = {}
        players_agg = {}
        all_player_shots = {}

        for mid, html in zip(match_ids, html_results):
            if isinstance(html, Exception):
                continue
            m_props = extract_next_data(html)
            general = m_props.get("general", {})
            header = m_props.get("header", {})
            content = m_props.get("content", {})

            h_team = general.get("homeTeam", {}).get("name", "")
            a_team = general.get("awayTeam", {}).get("name", "")
            h_id = general.get("homeTeam", {}).get("id")
            teams_header = header.get("teams", [{}, {}])
            h_goals = teams_header[0].get("score", 0)
            a_goals = teams_header[1].get("score", 0)

            # Extract team xG from top stats
            h_xg, a_xg = 0.0, 0.0
            for group in (
                content.get("stats", {})
                .get("Periods", {})
                .get("All", {})
                .get("stats", [])
            ):
                for item in group.get("stats", []):
                    if item.get("key") == "expected_goals":
                        vals = item.get("stats", [0, 0])
                        h_xg, a_xg = float(vals[0] or 0), float(vals[1] or 0)

            match_records[mid] = {
                "id": mid,
                "datetime": general.get("matchTimeUTCDate"),
                "h": {"title": h_team},
                "a": {"title": a_team},
                "goals": {"h": h_goals, "a": a_goals},
                "xG": {"h": h_xg, "a": a_xg},
            }

            # Extract shots (normalize 105x68 pitch to 0-1 scale)
            for s in content.get("shotmap", {}).get("shots", []):
                pid = str(s.get("playerId", ""))
                if not pid:
                    continue
                norm_x = round(float(s.get("x", 0)) / 105.0, 4)
                norm_y = round(float(s.get("y", 0)) / 68.0, 4)
                event_type = s.get("eventType", "")
                result_label = "Goal" if event_type == "Goal" else event_type

                all_player_shots.setdefault(pid, []).append({
                    "id": str(s.get("id", "")),
                    "match_id": mid,
                    "season": season_year,
                    "X": norm_x,
                    "Y": norm_y,
                    "xG": float(s.get("expectedGoals") or 0),
                    "result": result_label,
                    "minute": s.get("min", 0),
                    "shotType": s.get("shotType", "Unknown"),
                    "situation": s.get("situation", "OpenPlay"),
                    "date": str(general.get("matchTimeUTCDate", ""))[:10],
                })

            # Extract per-player match stats
            for pid, pdata in content.get("playerStats", {}).items():
                pid = str(pid)
                team_name = h_team if pdata.get("teamId") == h_id else a_team
                pos_raw = str(pdata.get("positionStringShort", "M"))
                pos_mapped = (
                    "GK"
                    if "GK" in pos_raw
                    else (
                        "D"
                        if any(k in pos_raw for k in ["B", "CB", "WB"])
                        else (
                            "F"
                            if any(
                                k in pos_raw for k in ["ST", "CF", "LW", "RW", "FW"]
                            )
                            else "M"
                        )
                    )
                )

                flat_stats = {}
                for grp in pdata.get("stats", []):
                    for k, v in grp.get("stats", {}).items():
                        flat_stats[k] = v.get("stat", {}).get("value", 0)

                entry = players_agg.setdefault(
                    pid,
                    {
                        "id": pid,
                        "player_name": pdata.get("name", "Unknown"),
                        "team_title": team_name,
                        "position": pos_mapped,
                        "games": 0,
                        "time": 0,
                        "goals": 0,
                        "xG": 0.0,
                        "shots": 0,
                        "assists": 0,
                        "xA": 0.0,
                        "key_passes": 0,
                    },
                )
                mins = float(flat_stats.get("minutes_played") or 0)
                if mins > 0:
                    entry["games"] += 1
                    entry["time"] += int(mins)
                    entry["goals"] += int(flat_stats.get("goals") or 0)
                    entry["xG"] += float(
                        flat_stats.get("expected_goals") or 0
                    )
                    entry["shots"] += int(flat_stats.get("total_shots") or 0)
                    entry["assists"] += int(flat_stats.get("assists") or 0)
                    entry["xA"] += float(
                        flat_stats.get("expected_assists") or 0
                    )
                    entry["key_passes"] += int(
                        flat_stats.get("chances_created") or 0
                    )

        team_last_n_matches = {}
        for team, mids in team_last_n_ids.items():
            rows = [match_records[m] for m in mids if m in match_records]
            team_last_n_matches[team] = pd.DataFrame(rows)

        return {
            "playersData": list(players_agg.values()),
            "recentMatchIds": set(match_ids),
            "results": pd.DataFrame(list(match_records.values())),
            "teamLastN": team_last_n_matches,
            "allPlayerShots": all_player_shots,
        }


# --- 3. DATA LOADERS ---
@st.cache_data(ttl=1800)
def load_match_data(season_year=2026, window=5):
    try:
        data = asyncio.run(
            fetch_recent_league_data_with_shots(season_year, window)
        )
        if not data or "playersData" not in data:
            st.warning("No data available for the selected season.")
            return None
        return data
    except Exception as e:
        st.error(f"Error fetching match data: {e}")
        return None


with st.spinner(
    f"Loading league data and recent shots for the last {gw_window} matches..."
):
    data = load_match_data(selected_season, gw_window)

if not data:
    st.info("No data available for the selected parameters.")
else:
    recent_match_ids = data["recentMatchIds"]
    all_player_shots = data.get("allPlayerShots", {})

    tab1, tab2, tab3 = st.tabs([
        "⚽ Player Metrics",
        "🎯 Recent Shot Maps & Zones",
        "🛡️ Recent Team xGA",
    ])

    # ==========================================
    # TAB 1: PLAYER METRICS & FILTERS
    # ==========================================
    with tab1:
        df_players = pd.DataFrame(data["playersData"])

        if df_players.empty:
            st.warning("No player match data returned for this window.")
        else:
            numeric_cols = [
                "games",
                "time",
                "goals",
                "xG",
                "shots",
                "assists",
                "xA",
                "key_passes",
            ]
            for col in numeric_cols:
                if col in df_players.columns:
                    df_players[col] = pd.to_numeric(
                        df_players[col], errors="coerce"
                    ).fillna(0)

            df_players["xG_p90"] = (
                df_players["xG"] / df_players["time"].replace(0, 1)
            ) * 90
            df_players["xA_p90"] = (
                df_players["xA"] / df_players["time"].replace(0, 1)
            ) * 90
            df_players["shots_p90"] = (
                df_players["shots"] / df_players["time"].replace(0, 1)
            ) * 90
            df_players["key_passes_p90"] = (
                df_players["key_passes"] / df_players["time"].replace(0, 1)
            ) * 90

            df_players["Pos_Categories"] = df_players["position"].apply(
                map_position_category
            )

            st.sidebar.markdown("---")
            st.sidebar.header("🔍 Filters")

            teams = ["All"] + sorted(
                df_players["team_title"].dropna().unique().tolist()
            )
            selected_team = st.sidebar.selectbox("Filter by Team", teams)

            selected_position = st.sidebar.selectbox
