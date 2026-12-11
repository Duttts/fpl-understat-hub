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
CURRENT_SEASON_START = 2026

selected_season = st.sidebar.selectbox(
    "Select Season",
    options=[2026, 2025, 2024, 2023],
    format_func=lambda x: f"{x}/{x+1}",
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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


# --- SAFE ACCESSOR & HELPER FUNCTIONS ---
def safe_get(obj, *keys, default=None):
    """Safely traverse nested dicts even when an intermediate value is None."""
    cur = obj
    for key in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
        if cur is None:
            return default
    return cur


def safe_list(obj, *keys):
    """Safely traverse nested dicts and guarantee a list return."""
    val = safe_get(obj, *keys, default=[])
    return val if isinstance(val, list) else []


def run_async(coro):
    """Run an async coroutine safely whether or not an event loop is already active."""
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
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return {}
    try:
        parsed = json.loads(script.string)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    page_props = safe_get(parsed, "props", "pageProps", default={})
    return page_props if isinstance(page_props, dict) else {}


async def fetch_html(
    session: aiohttp.ClientSession, url: str, sem: asyncio.Semaphore
) -> tuple[int, str]:
    async with sem:
        async with session.get(url, headers=HEADERS) as resp:
            text = await resp.text()
            return resp.status, text


# --- ASYNC FETCHERS ---
async def fetch_recent_league_data_with_shots(
    season_year, recent_matches_count=5
):
    base_url = "https://www.fotmob.com/leagues/47/table/premier-league"
    if season_year == CURRENT_SEASON_START:
        league_url = base_url
    else:
        league_url = f"{base_url}?season={season_year}-{season_year + 1}"

    timeout = aiohttp.ClientTimeout(total=20, connect=8, sock_read=12)
    connector = aiohttp.TCPConnector(limit=6)
    sem = asyncio.Semaphore(5)

    async with aiohttp.ClientSession(
        connector=connector, timeout=timeout
    ) as session:
        # 1. Fetch league fixtures
        status_code, league_html = await fetch_html(session, league_url, sem)
        if status_code != 200:
            return {"_error": f"FotMob returned HTTP {status_code} for {league_url}"}

        page_props = extract_next_data(league_html)
        if not page_props:
            return {
                "_error": "Could not find __NEXT_DATA__ in league HTML (possible bot challenge)."
            }

        matches_raw = safe_list(page_props, "fixtures", "allMatches") or safe_list(
            page_props, "matches", "allMatches"
        )

        finished = []
        for m in matches_raw:
            if not isinstance(m, dict):
                continue
            if safe_get(m, "status", "finished"):
                home_name = safe_get(m, "home", "name")
                away_name = safe_get(m, "away", "name")
                page_url = m.get("pageUrl")
                if m.get("id") and page_url and home_name and away_name:
                    finished.append({
                        "id": str(m["id"]),
                        "pageUrl": (
                            f"https://www.fotmob.com{page_url}"
                            if str(page_url).startswith("/")
                            else str(page_url)
                        ),
                        "datetime": safe_get(m, "status", "utcTime"),
                        "home_team": home_name,
                        "away_team": away_name,
                    })

        if not finished:
            return {
                "_error": f"No finished fixtures found for season {season_year}/{season_year + 1}."
            }

        df_fixtures = pd.DataFrame(finished)
        df_fixtures["datetime"] = pd.to_datetime(
            df_fixtures["datetime"], errors="coerce"
        )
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
            fetch_html(session, recent_match_urls[mid], sem)
            for mid in match_ids
        ]
        html_results = await asyncio.gather(*html_tasks, return_exceptions=True)

        match_records = {}
        players_agg = {}
        all_player_shots = {}

        for mid, res in zip(match_ids, html_results):
            if isinstance(res, Exception) or not isinstance(res, tuple):
                continue
            m_status, html = res
            if m_status != 200 or not isinstance(html, str):
                continue

            m_props = extract_next_data(html)
            if not m_props:
                continue

            general = safe_get(m_props, "general", default={})
            header = safe_get(m_props, "header", default={})
            content = safe_get(m_props, "content", default={})

            h_team = safe_get(general, "homeTeam", "name", default="")
            a_team = safe_get(general, "awayTeam", "name", default="")
            h_id = safe_get(general, "homeTeam", "id")

            teams_header = safe_list(header, "teams")
            h_goals = (
                safe_get(teams_header[0], "score", default=0)
                if len(teams_header) > 0
                else 0
            )
            a_goals = (
                safe_get(teams_header[1], "score", default=0)
                if len(teams_header) > 1
                else 0
            )

            # Extract team xG from top stats
            h_xg, a_xg = 0.0, 0.0
            for group in safe_list(content, "stats", "Periods", "All", "stats"):
                for item in safe_list(group, "stats"):
                    if isinstance(item, dict) and item.get("key") == "expected_goals":
                        vals = item.get("stats")
                        if isinstance(vals, list) and len(vals) >= 2:
                            h_xg = float(vals[0] or 0)
                            a_xg = float(vals[1] or 0)

            match_records[mid] = {
                "id": mid,
                "datetime": safe_get(general, "matchTimeUTCDate"),
                "h_team": h_team,
                "a_team": a_team,
                "h_goals": float(h_goals or 0),
                "a_goals": float(a_goals or 0),
                "h_xg": h_xg,
                "a_xg": a_xg,
            }

            # Extract shots (normalize 105x68 pitch to 0-1 scale)
            for s in safe_list(content, "shotmap", "shots"):
                if not isinstance(s, dict):
                    continue
                pid = str(s.get("playerId") or "")
                if not pid:
                    continue
                norm_x = round(float(s.get("x") or 0) / 105.0, 4)
                norm_y = round(float(s.get("y") or 0) / 68.0, 4)
                event_type = str(s.get("eventType") or "")
                result_label = "Goal" if event_type == "Goal" else event_type

                all_player_shots.setdefault(pid, []).append({
                    "id": str(s.get("id") or ""),
                    "match_id": mid,
                    "season": season_year,
                    "X": norm_x,
                    "Y": norm_y,
                    "zone": classify_shot_zone(norm_x, norm_y),
                    "xG": float(s.get("expectedGoals") or 0),
                    "result": result_label,
                    "minute": s.get("min") or 0,
                    "shotType": s.get("shotType") or "Unknown",
                    "situation": s.get("situation") or "OpenPlay",
                    "date": str(safe_get(general, "matchTimeUTCDate", default=""))[:10],
                })

            # Extract per-player match stats
            player_stats = safe_get(content, "playerStats", default={})
            if isinstance(player_stats, dict):
                for pid, pdata in player_stats.items():
                    if not isinstance(pdata, dict):
                        continue
                    pid = str(pid)
                    team_name = h_team if pdata.get("teamId") == h_id else a_team
                    pos_raw = str(pdata.get("positionStringShort") or "M")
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
                    for grp in safe_list(pdata, "stats"):
                        grp_stats = safe_get(grp, "stats", default={})
                        if isinstance(grp_stats, dict):
                            for k, v in grp_stats.items():
                                flat_stats[k] = safe_get(v, "stat", "value", default=0)

                    entry = players_agg.setdefault(
                        pid,
                        {
                            "id": pid,
                            "player_name": pdata.get("name") or "Unknown",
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
@st.cache_data(ttl=1800, show_spinner=False)
def load_match_data(season_year=2026, window=5):
    return run_async(fetch_recent_league_data_with_shots(season_year, window))


status_box = st.empty()
status_box.info(
    f"Fetching Premier League fixtures and last {gw_window} matches per team..."
)

try:
    data = load_match_data(selected_season, gw_window)
except Exception as e:
    status_box.empty()
    st.error(f"Error fetching match data: {e}")
    data = None
else:
    status_box.empty()

if not data:
    st.info("No data available for the selected parameters.")
elif "_error" in data:
    st.warning(data["_error"])
    st.info("No data available for the selected parameters.")
else:
    recent_match_ids = data.get("recentMatchIds", set())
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
        df_players = pd.DataFrame(data.get("playersData", []))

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
