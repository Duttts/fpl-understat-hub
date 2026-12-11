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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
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
    parsed = json.loads(script.string)
    if not isinstance(parsed, dict):
        return {}
    page_props = safe_get(parsed, "props", "pageProps", default={})
    return page_props if isinstance(page_props, dict) else {}


async def fetch_html(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, headers=HEADERS, timeout=20) as resp:
        resp.raise_for_status()
        return await resp.text()


# --- ASYNC FETCHERS ---
async def fetch_recent_league_data_with_shots(
    season_year, recent_matches_count=5
):
    season_slug = f"{season_year}-{season_year + 1}"
    league_url = (
        f"https://www.fotmob.com/leagues/47/overview/premier-league?season={season_slug}"
    )

    connector = aiohttp.TCPConnector(limit=8)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Fetch league fixtures
        league_html = await fetch_html(session, league_url)
        page_props = extract_next_data(league_html)
        if not page_props:
            return None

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
            return None

        df_fixtures = pd.DataFrame(finished)
        df_fixtures["datetime"] = pd.to_datetime(
            df_fixtures["datetime"], errors="coerce"
        )
        df_fixtures = df
