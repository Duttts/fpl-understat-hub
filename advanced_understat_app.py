import asyncio
import hashlib
import os

import aiohttp
import numpy as np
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
    "team form, and **historical backtests** based on **each team's last N completed matches** via PitchAPI."
)

# --- 2. SIDEBAR CONFIG ---
CURRENT_SEASON_START = 2026
API_BASE = "https://api.pitchapi.dev/v1"


def _get_secret_key() -> str:
    try:
        val = st.secrets.get("PITCHAPI_API_KEY", "")
        return str(val or "")
    except Exception:
        return ""


env_key = os.getenv("PITCHAPI_API_KEY", "") or _get_secret_key()
api_key = st.sidebar.text_input(
    "PitchAPI Key (X-API-KEY)",
    value=env_key,
    type="password",
    help="Set PITCHAPI_API_KEY in env/Streamlit Secrets or paste your pk_live_ key here.",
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
if st.sidebar.button("🔄 Force Refresh (Clear Cache)", use_container_width=True):
    st.cache_data.clear()
    st.rerun()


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


def _normalize_coords(raw_x: float, raw_y: float) -> tuple[float, float]:
    """Handles both 0..1 normalized and 105x68 pitch coordinates."""
    norm_x = raw_x if raw_x <= 1.5 else raw_x / 105.0
    norm_y = raw_y if raw_y <= 1.5 else raw_y / 68.0
    return round(float(np.clip(norm_x, 0.0, 1.0)), 4), round(float(np.clip(norm_y, 0.0, 1.0)), 4)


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
    retries: int = 3,
):
    url = f"{API_BASE}{path}"
    for attempt in range(retries + 1):
        async with sem:
            try:
                async with session.get(url, headers=headers, params=params) as resp:
                    status = resp.status
                    try:
                        body = await resp.json()
                    except Exception:
                        text = await resp.text()
                        body = {"_raw_text": text[:300]}
            except Exception as exc:
                if attempt < retries:
                    await asyncio.sleep(0.6 * (2**attempt))
                    continue
                return "EXC", {"error": str(exc)}

        if status in (429, 500, 502, 503, 504) and attempt < retries:
            await asyncio.sleep(1.0 * (2**attempt))
            continue
        return status, body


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


def assign_approximate_gws(df_fix: pd.DataFrame) -> pd.DataFrame:
    """Assigns sequential GW numbers (1..N) based on match chronological order."""
    out = df_fix.copy().sort_values(["datetime", "id"]).reset_index(drop=True)
    n_teams = max(1, len(set(out["home_team"]).union(set(out["away_team"]))))
    matches_per_gw = max(1, n_teams // 2)
    out["gw"] = (np.arange(len(out)) // matches_per_gw) + 1
    return out


def _resolve_shot_team(shot: dict, meta: dict) -> str:
    team_obj = shot.get("team") if isinstance(shot.get("team"), dict) else {}
    tname = str(shot.get("team_name") or team_obj.get("name") or "").strip()
    if tname:
        return tname

    side = str(shot.get("side") or shot.get("team_side") or "").strip().lower()
    if side in {"home", "h"}:
        return str(meta.get("home_team") or "")
    if side in {"away", "a"}:
        return str(meta.get("away_team") or "")

    team_id = str(shot.get("team_id") or team_obj.get("id") or "").strip()
    if team_id and team_id == str(meta.get("home_team_id") or ""):
        return str(meta.get("home_team") or "")
    if team_id and team_id == str(meta.get("away_team_id") or ""):
        return str(meta.get("away_team") or "")
    return ""


def _player_key(pid: str, pname: str, team: str) -> str:
    clean_name = pname.strip().lower()
    clean_team = team.strip().lower()
    if pid and clean_team:
        return f"{pid}::{clean_team}"
    return f"{clean_name}::{clean_team}" if clean_team else (pid or clean_name)


def _extract_error_detail(body) -> str:
    if isinstance(body, dict):
        return str(
            body.get("error") or body.get("message") or body.get("_raw_text") or ""
        )[:120]
    return ""


async def fetch_recent_pitchapi_data(
    api_key_val: str,
    season_year: int,
    recent_matches_count: int = 5,
    override_league_id: str = "",
):
    if not api_key_val.strip():
        return {
            "_error": "Missing PitchAPI key. Enter it in the sidebar or PITCHAPI_API_KEY."
        }

    headers = {
        "X-API-KEY": api_key_val.strip(),
        "Accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=25)
    connector = aiohttp.TCPConnector(limit=4)
    sem = asyncio.Semaphore(2)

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
            detail = _extract_error_detail(body)
            return {
                "_error": f"PitchAPI matches request failed (HTTP {status}). {detail}".strip()
            }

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
            home_name = (
                home_obj.get("name") if isinstance(home_obj, dict) else str(home_obj)
            )
            away_name = (
                away_obj.get("name") if isinstance(away_obj, dict) else str(away_obj)
            )
            if not home_name or not away_name:
                continue
            fixtures.append({
                "id": str(m["id"]),
                "datetime": m.get("time_utc") or m.get("date"),
                "home_team": home_name,
                "away_team": away_name,
                "home_team_id": str(home_obj.get("id") or "") if isinstance(home_obj, dict) else "",
                "away_team_id": str(away_obj.get("id") or "") if isinstance(away_obj, dict) else "",
                "home_goals": float(m.get("score_home") or 0),
                "away_goals": float(m.get("score_away") or 0),
            })

        if not fixtures:
            return {"_error": "Could not parse team names from match fixtures."}

        df_fix = pd.DataFrame(fixtures)
        df_fix["datetime"] = pd.to_datetime(df_fix["datetime"], errors="coerce")
        df_fix = assign_approximate_gws(df_fix)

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

        all_match_ids = df_fix["id"].tolist()
        match_lookup = df_fix.set_index("id").to_dict("index")

        shot_tasks = [
            fetch_json(session, f"/matches/{mid}/shots", headers, sem)
            for mid in all_match_ids
        ]
        shot_results = await asyncio.gather(*shot_tasks, return_exceptions=True)

        shot_rows = []
        match_player_rows = []
        player_agg = {}
        diagnostics = []
        raw_samples = {}

        for mid, res in zip(all_match_ids, shot_results):
            meta = match_lookup.get(mid, {})
            match_label = f"{meta.get('home_team', '?')} vs {meta.get('away_team', '?')}"
            is_recent = mid in recent_match_ids

            if isinstance(res, Exception) or not isinstance(res, tuple):
                diagnostics.append({
                    "match_id": mid,
                    "match": match_label,
                    "date": str(meta.get("datetime") or "")[:10],
                    "is_recent": is_recent,
                    "status": "EXC",
                    "shots_count": 0,
                    "detail": str(res)[:120] if isinstance(res, Exception) else "Unexpected response tuple",
                })
                continue

            m_status, m_body = res
            if m_status != 200:
                diagnostics.append({
                    "match_id": mid,
                    "match": match_label,
                    "date": str(meta.get("datetime") or "")[:10],
                    "is_recent": is_recent,
                    "status": m_status,
                    "shots_count": 0,
                    "detail": _extract_error_detail(m_body),
                })
                if is_recent:
                    raw_samples[mid] = m_body
                continue

            shots = _extract_shots_list(_unwrap_data(m_body))
            diagnostics.append({
                "match_id": mid,
                "match": match_label,
                "date": str(meta.get("datetime") or "")[:10],
                "is_recent": is_recent,
                "status": m_status,
                "shots_count": len(shots),
                "detail": "Empty/unrecognized payload" if len(shots) == 0 else "",
            })
            if len(shots) == 0 and is_recent:
                raw_samples[mid] = m_body

            match_gw = int(meta.get("gw") or 0)
            match_dt = meta.get("datetime")
            per_match_players = {}

            for s in shots:
                player_obj = s.get("player") if isinstance(s.get("player"), dict) else {}
                pid = str(s.get("player_id") or player_obj.get("id") or "")
                pname = str(s.get("player_name") or player_obj.get("name") or "Unknown")
                tname = _resolve_shot_team(s, meta)

                raw_x = float(s.get("x") or 0.0)
                raw_y = float(s.get("y") or 0.0)
                norm_x, norm_y = _normalize_coords(raw_x, raw_y)
                zone = classify_shot_zone(norm_x, norm_y)
                in_box = zone != "Outside Box"

                xg = float(s.get("xg") or s.get("expected_goals") or 0.0)
                event_type = str(
                    s.get("outcome") or s.get("event_type") or s.get("result") or ""
                ).lower()
                is_own_goal = "own" in event_type
                is_goal = event_type == "goal" and not is_own_goal

                shot_rows.append({
                    "shot_id": str(s.get("id") or ""),
                    "match_id": mid,
                    "gw": match_gw,
                    "is_recent": is_recent,
                    "player_id": pid,
                    "player_name": pname,
                    "team": tname,
                    "X": norm_x,
                    "Y": norm_y,
                    "zone": zone,
                    "in_box": in_box,
                    "xG": xg,
                    "result": "Own Goal" if is_own_goal else ("Goal" if is_goal else (event_type or "Shot")),
                    "minute": s.get("minute") or 0,
                    "date": str(match_dt or "")[:10],
                })

                key = _player_key(pid, pname, tname)
                mp = per_match_players.setdefault(
                    key,
                    {
                        "match_id": mid,
                        "gw": match_gw,
                        "datetime": match_dt,
                        "player_id": pid,
                        "player_name": pname,
                        "team": tname,
                        "shots": 0,
                        "shots_in_box": 0,
                        "shots_outside_box": 0,
                        "goals": 0,
                        "xG": 0.0,
                    },
                )
                if tname and not mp["team"]:
                    mp["team"] = tname
                mp["shots"] += 1
                mp["shots_in_box"] += int(in_box)
                mp["shots_outside_box"] += int(not in_box)
                mp["goals"] += int(is_goal)
                mp["xG"] += xg

                if is_recent:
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

            match_player_rows.extend(per_match_players.values())

        players_rows = []
        for row in player_agg.values():
            team_window_matches = len(team_last_n_ids.get(row["team"], []))
            players_rows.append({
                "player_id": row["player_id"],
                "player_name": row["player_name"],
                "team": row["team"],
                "window_matches": team_window_matches,
                "matches_with_shots": len(row["matches_with_shots"]),
                "shots": row["shots"],
                "shots_in_box": row["shots_in_box"],
                "shots_outside_box": row["shots_outside_box"],
                "in_box_pct": (
                    round(100.0 * row["shots_in_box"] / row["shots"], 1)
                    if row["shots"]
                    else 0.0
                ),
                "goals": row["goals"],
                "xG": round(row["xG"], 2),
            })

        return {
            "players_df": pd.DataFrame(players_rows),
            "shots_df": pd.DataFrame(shot_rows),
            "match_players_df": pd.DataFrame(match_player_rows),
            "fixtures_df": df_fix[df_fix["id"].isin(recent_match_ids)],
            "all_fixtures_df": df_fix,
            "diagnostics_df": pd.DataFrame(diagnostics),
            "raw_samples": raw_samples,
            "team_last_n_ids": team_last_n_ids,
        }


def run_box_shot_backtest(
    match_players_df: pd.DataFrame,
    lookback_matches: int,
    horizon_gws: int,
    top_k: int,
    goal_pts: float = 4.0,
    fpl_df: pd.DataFrame | None = None,
):
    if match_players_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    mp = match_players_df.copy()
    mp["gw"] = pd.to_numeric(mp["gw"], errors="coerce")
    mp = mp.dropna(subset=["gw"])
    mp["gw"] = mp["gw"].astype(int)
    mp["p_key"] = mp.apply(
        lambda r: _player_key(str(r.get("player_id") or ""), str(r.get("player_name") or ""), str(r.get("team") or "")),
        axis=1,
    )

    if fpl_df is not None and not fpl_df.empty:
        fpl_clean = fpl_df.copy()
        fpl_clean["gw"] = pd.to_numeric(fpl_clean["gw"], errors="coerce")
        fpl_clean["points"] = pd.to_numeric(fpl_clean["points"], errors="coerce")
        fpl_clean = fpl_clean.dropna(subset=["gw", "points"])
        fpl_clean["gw"] = fpl_clean["gw"].astype(int)
        fpl_clean["key"] = fpl_clean["player_name"].astype(str).str.strip().str.lower()
        gw_pts_lookup = fpl_clean.groupby(["key", "gw"])["points"].sum().to_dict()
        use_fpl = True
    else:
        mp["proxy_pts"] = mp["goals"] * goal_pts
        mp["key"] = mp["player_name"].astype(str).str.strip().str.lower()
        gw_pts_lookup = mp.groupby(["key", "gw"])["proxy_pts"].sum().to_dict()
        use_fpl = False

    gws = sorted(mp["gw"].unique().tolist())
    summary_rows = []
    snapshot_rows = []

    for cutoff_gw in gws:
        future_gws = [g for g in range(cutoff_gw + 1, cutoff_gw + 1 + horizon_gws)]
        if not future_gws or max(future_gws) > max(gws):
            continue

        past = mp[mp["gw"] <= cutoff_gw].sort_values(["gw", "match_id"])
        trailing = past.groupby("p_key", as_index=False).tail(lookback_matches)

        feat = trailing.groupby(["p_key", "player_name", "team"], as_index=False).agg(
            trailing_ibox_shots=("shots_in_box", "sum"),
            trailing_shots=("shots", "sum"),
            trailing_xg=("xG", "sum"),
        )
        if len(feat) < max(top_k, 5):
            continue

        feat["trailing_xg_per_shot"] = (
            (feat["trailing_xg"] / feat["trailing_shots"].replace(0, np.nan))
            .fillna(0.0)
            .round(3)
        )

        feat["key"] = feat["player_name"].astype(str).str.strip().str.lower()
        feat["forward_pts"] = feat["key"].apply(
            lambda k: sum(gw_pts_lookup.get((k, g), 0.0) for g in future_gws)
        )
        feat["forward_goals"] = feat["p_key"].apply(
            lambda pk: mp[(mp["p_key"] == pk) & (mp["gw"].isin(future_gws))]["goals"].sum()
        )

        corr = feat["trailing_ibox_shots"].rank().corr(feat["forward_pts"].rank())
        if pd.isna(corr):
            corr = 0.0

        top_box = feat.sort_values(
            ["trailing_ibox_shots", "trailing_xg"], ascending=False
        ).head(top_k)
        top_actual = set(
            feat.sort_values("forward_pts", ascending=False).head(top_k)["p_key"]
        )
        hit_rate = (
            top_box["p_key"].isin(top_actual).mean() * 100.0
            if not top_box.empty
            else 0.0
        )

        summary_rows.append({
            "cutoff_gw": cutoff_gw,
            "horizon_gws": horizon_gws,
            "spearman_corr": round(float(corr), 3),
            f"top_{top_k}_hit_rate_pct": round(float(hit_rate), 1),
            f"top_{top_k}_avg_fwd_pts": round(float(top_box["forward_pts"].mean()), 2),
            "metric_source": "FPL CSV" if use_fpl else f"Goals x {goal_pts:g}",
        })

        for _, r in top_box.iterrows():
            snapshot_rows.append({
                "cutoff_gw": cutoff_gw,
                "player_name": r["player_name"],
                "team": r["team"],
                "trailing_ibox_shots": int(r["trailing_ibox_shots"]),
                "trailing_xg": round(float(r["trailing_xg"]), 2),
                "trailing_xg_per_shot": float(r["trailing_xg_per_shot"]),
                "forward_pts": round(float(r["forward_pts"]), 2),
                "forward_goals": int(r["forward_goals"]),
                "hit_top_k": r["p_key"] in top_actual,
            })

    return pd.DataFrame(summary_rows), pd.DataFrame(snapshot_rows)


@st.cache_data(ttl=1800, show_spinner=False)
def load_data(key_hash: str, raw_key: str, season: int, window: int, league_override: str):
    return run_async(
        fetch_recent_pitchapi_data(raw_key, season, window, league_override)
    )


key_hash = hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()[:16] if api_key.strip() else ""
data = load_data(key_hash, api_key, selected_season, gw_window, league_id_override)

if "_error" in data:
    st.warning(data["_error"])
    st.stop()

df_players = data["players_df"]
df_shots = data["shots_df"]
df_match_players = data.get("match_players_df", pd.DataFrame())
df_diag = data.get("diagnostics_df", pd.DataFrame())
raw_samples = data.get("raw_samples", {})

if not df_diag.empty:
    recent_diag = df_diag[df_diag["is_recent"]]
    failed_recent = recent_diag[recent_diag["status"] != 200]
    empty_recent = recent_diag[(recent_diag["status"] == 200) & (recent_diag["shots_count"] == 0)]
    if not failed_recent.empty or not empty_recent.empty:
        st.warning(
            f"⚠️ Recent window issues: **{len(failed_recent)} failed requests**, "
            f"**{len(empty_recent)} 200 OK with 0 shots** (out of {len(recent_diag)} matches). "
            "Check **Fetch Diagnostics & Raw Payload Inspector** in Tab 3."
        )

tab1, tab2, tab3, tab4 = st.tabs([
    "🎯 Shots In Box Leaderboard",
    "🗺️ Player Shot Map",
    "📋 Recent Team Matches & Diagnostics",
    "⏪ Backtest (Box Shots vs Future Points)",
])

with tab1:
    if df_players.empty:
        st.info("No shot data returned for this window.")
    else:
        view = df_players.copy()
        view["xg_per_shot"] = (
            (view["xG"] / view["shots"].replace(0, pd.NA)).fillna(0.0).round(3)
        )

        c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
        search = c1.text_input("Filter player (e.g. Haaland)", "")
        min_ibox = c2.slider("Min Shots in Box", min_value=0, max_value=20, value=0)
        min_xg = c3.number_input("Min Total xG", min_value=0.0, max_value=10.0, value=0.0, step=0.2)
        min_xg_ps = c4.number_input("Min xG per Shot", min_value=0.0, max_value=1.0, value=0.0, step=0.05)

        if search.strip():
            view = view[view["player_name"].str.contains(search.strip(), case=False, na=False)]
        view = view[
            (view["shots_in_box"] >= min_ibox)
            & (view["xG"] >= min_xg)
            & (view["xg_per_shot"] >= min_xg_ps)
        ]

        sort_by = st.selectbox("Sort by", options=["shots_in_box", "xG", "xg_per_shot", "goals", "shots"], index=0)
        view = view.sort_values([sort_by, "xG"], ascending=False)
        st.dataframe(view, width="stretch", hide_index=True)

with tab2:
    if df_shots.empty:
        st.info("No shots available to plot.")
    else:
        recent_shots = df_shots[df_shots["is_recent"]] if "is_recent" in df_shots else df_shots
        player_names = sorted(recent_shots["player_name"].dropna().unique().tolist())
        default_idx = next((i for i, n in enumerate(player_names) if "haaland" in n.lower()), 0)
        chosen = st.selectbox("Select Player", player_names, index=default_idx)
        p_shots = recent_shots[recent_shots["player_name"] == chosen]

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
        st.plotly_chart(fig, width="stretch")

with tab3:
    st.markdown("**Recent Window Fixtures**")
    st.dataframe(data["fixtures_df"].sort_values("datetime", ascending=False), width="stretch", hide_index=True)
    if not df_diag.empty:
        st.markdown("**Fetch Diagnostics (Recent Window First)**")
        st.dataframe(
            df_diag.sort_values(["is_recent", "date"], ascending=[False, False]),
            width="stretch",
            hide_index=True,
        )
    if raw_samples:
        with st.expander("🔍 Inspect Raw Payload for a Failed / 0-Shot Recent Match"):
            sample_id = st.selectbox("Choose match_id", list(raw_samples.keys()))
            st.json(raw_samples[sample_id])

with tab4:
    st.subheader("Historical Backtest: Trailing In-Box Shots → Next N GWs")
    c1, c2, c3, c4 = st.columns(4)
    horizon_gws = c1.slider("Forward Horizon (GWs)", min_value=1, max_value=6, value=3)
    top_k = c2.slider("Top-K Shooters", min_value=5, max_value=25, value=10)
    goal_pts = c3.number_input("Proxy Goal Pts", min_value=1.0, max_value=10.0, value=4.0, step=0.5)
    fpl_upload = c4.file_uploader("Optional FPL Points CSV", type=["csv"])

    fpl_df = None
    if fpl_upload is not None:
        try:
            fpl_df = pd.read_csv(fpl_upload)
            required = {"player_name", "gw", "points"}
            if not required.issubset(fpl_df.columns):
                st.warning(f"CSV must include columns: {sorted(required)}")
                fpl_df = None
        except Exception as e:
            st.warning(f"Could not read CSV: {e}")
            fpl_df = None

    summary_df, snap_df = run_box_shot_backtest(
        df_match_players,
        lookback_matches=gw_window,
        horizon_gws=horizon_gws,
        top_k=top_k,
        goal_pts=goal_pts,
        fpl_df=fpl_df,
    )

    if summary_df.empty:
        st.info("Not enough completed GWs in this season yet to run a multi-GW backtest.")
    else:
        m1, m2, m3 = st.columns(3)
        m1.metric("Avg Spearman Rank Corr", f"{summary_df['spearman_corr'].mean():.3f}")
        m2.metric(f"Avg Top-{top_k} Hit Rate", f"{summary_df[f'top_{top_k}_hit_rate_pct'].mean():.1f}%")
        m3.metric(f"Avg Forward Pts (Top {top_k})", f"{summary_df[f'top_{top_k}_avg_fwd_pts'].mean():.2f}")

        fig_corr = px.line(
            summary_df,
            x="cutoff_gw",
            y="spearman_corr",
            markers=True,
            title=f"Spearman Correlation: Trailing {gw_window}-Match Box Shots vs Next {horizon_gws} GWs",
        )
        st.plotly_chart(fig_corr, width="stretch")
        st.dataframe(summary_df, width="stretch", hide_index=True)

        if not snap_df.empty:
            st.session_state.setdefault("hidden_snap_players", set())
            cutoffs = sorted(snap_df["cutoff_gw"].unique().tolist(), reverse=True)
            s_col1, s_col2, s_col3 = st.columns([2, 1, 1])
            chosen_gw = s_col1.selectbox("Inspect Historical Snapshot at Cutoff GW", cutoffs)
            min_snap_xg_ps = s_col2.number_input("Min xG per Shot (Snapshot)", min_value=0.0, max_value=1.0, value=0.0, step=0.05)
            if s_col3.button("Reset hidden", key=f"reset_snap_{chosen_gw}", use_container_width=True):
                st.session_state["hidden_snap_players"] = {
                    item for item in st.session_state["hidden_snap_players"] if item[0] != chosen_gw
                }
                st.rerun()

            hidden_for_gw = {
                name for gw, name in st.session_state["hidden_snap_players"] if gw == chosen_gw
            }
            snap_view = snap_df[
                (snap_df["cutoff_gw"] == chosen_gw)
                & (snap_df["trailing_xg_per_shot"] >= min_snap_xg_ps)
                & (~snap_df["player_name"].isin(hidden_for_gw))
            ].sort_values("trailing_ibox_shots", ascending=False).copy()

            snap_view.insert(0, "hide", False)
            readonly_cols = [c for c in snap_view.columns if c != "hide"]
            edited = st.data_editor(
                snap_view,
                width="stretch",
                hide_index=True,
                disabled=readonly_cols,
                column_config={
                    "hide": st.column_config.CheckboxColumn("Hide", default=False),
                    "hit_top_k": st.column_config.CheckboxColumn("hit_top_k"),
                },
                key=f"snap_editor_{chosen_gw}_{min_snap_xg_ps}_{len(hidden_for_gw)}",
            )
            newly_hidden = set(edited.loc[edited["hide"], "player_name"])
            if newly_hidden:
                st.session_state["hidden_snap_players"].update((chosen_gw, name) for name in newly_hidden)
                st.rerun()
