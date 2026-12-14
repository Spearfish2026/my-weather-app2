import datetime
import json
import os
import math
import ephem
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import requests
import streamlit as st


# --- プリセットの読み込み・保存用ファイル ---
PRESET_FILE = "presets.json"

def load_presets():
    default_presets = {
        "出雲 (Izumo)": [35.36, 132.75],
        "猪目 (Inome)": [35.44, 132.71],
        "十六島 (Uppurui)": [35.46, 132.81],
        "鵜峠 (Udo)": [35.46, 132.75],
        "日御碕 (Hinomisaki)": [35.43, 132.63],
        "境港 (Sakaiminato)": [35.54, 133.23],
    }
    if os.path.exists(PRESET_FILE):
        try:
            with open(PRESET_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default_presets
    return default_presets

def save_presets(presets_dict):
    try:
        with open(PRESET_FILE, "w", encoding="utf-8") as f:
            json.dump(presets_dict, f, ensure_ascii=False, indent=4)
    except Exception as e:
        st.sidebar.error(f"プリセットの保存に失敗しました: {e}")


# --- 月齢＆潮名計算関数（女神転生風 0/8〜8/8 方式） ---
def get_moon_phase(date_obj):
    if isinstance(date_obj, datetime.date) and not isinstance(
        date_obj, datetime.datetime
    ):
        date_obj = datetime.datetime.combine(date_obj, datetime.time(12, 0))

    d = ephem.Date(date_obj)
    prev_nm = ephem.previous_new_moon(d)
    age = float(d - prev_nm)

    synodic_month = 29.53058882
    val = 4.0 * (1.0 - math.cos(2.0 * math.pi * age / synodic_month))
    phase_num = round(val)
    if phase_num > 8:
        phase_num = 8
    if phase_num < 0:
        phase_num = 0

    return f"{phase_num}/8", float(round(age, 1))


def get_tide_name(age):
    if (0 <= age < 3.0) or (13.8 <= age < 17.8) or (28.5 <= age):
        return "大潮"
    elif (3.0 <= age < 6.8) or (17.8 <= age < 21.6):
        return "中潮"
    elif (6.8 <= age < 9.8) or (21.6 <= age < 24.6):
        return "小潮"
    elif (9.8 <= age < 10.8) or (24.6 <= age < 25.6):
        return "長潮"
    elif (10.8 <= age < 13.8) or (25.6 <= age < 28.5):
        return "若潮"
    return "中潮"


# --- 山陰（日本海側）向けにスケール・日周成分を調整した潮汐計算関数 ---
def get_tide_series(date_obj, lon):
    if isinstance(date_obj, datetime.date) and not isinstance(
        date_obj, datetime.datetime
    ):
        date_obj = datetime.datetime.combine(date_obj, datetime.time(0, 0))

    d = ephem.Date(date_obj)
    prev_nm = ephem.previous_new_moon(d)
    m_age = float(d - prev_nm)

    # 大潮〜小潮で振幅が変動（大潮付近で最大約35、小潮・長潮付近で最小約5）
    semidiurnal_amp = 20.0 + 15.0 * math.cos(2.0 * math.pi * m_age / 14.76)
    # 1日周期の成分を少し混ぜて日ごとの山谷の変化をつける
    diurnal_amp = 5.0 + 3.0 * math.cos(2.0 * math.pi * m_age / 14.76)

    tide_heights = []
    for hour in range(24):
        # 半日周潮（12.42時間周期）＋ 日周潮（24.84時間周期）
        lunar_phase_semi = ((hour + (lon / 15.0) - (m_age * 0.8)) % 12.42) / 12.42
        lunar_phase_diurn = ((hour + (lon / 15.0) - (m_age * 0.8)) % 24.84) / 24.84

        height = (
            semidiurnal_amp * math.cos(2.0 * math.pi * lunar_phase_semi)
            + diurnal_amp * math.cos(2.0 * math.pi * lunar_phase_diurn - 0.6)
        )
        tide_heights.append(round(height, 1))
    return tide_heights


def get_tide_times(date_obj, lon):
    tides = get_tide_series(date_obj, lon)
    high_tides = []
    low_tides = []

    for i in range(1, 23):
        if tides[i] > tides[i - 1] and tides[i] > tides[i + 1]:
            high_tides.append(f"{i:02d}:00")
        elif tides[i] < tides[i - 1] and tides[i] < tides[i + 1]:
            low_tides.append(f"{i:02d}:00")

    high_str = "/".join(high_tides) if high_tides else "--:--"
    low_str = "/".join(low_tides) if low_tides else "--:--"

    return high_str, low_str


# --- 角度から矢印への変換 ---
def degree_to_arrow(deg):
    if deg is None or pd.isna(deg):
        return "-"
    arrows = ["↓", "↙", "←", "↖", "↑", "↗", "→", "↘"]
    idx = int((deg + 22.5) / 45) % 8
    return arrows[idx]


# --- 天気コードを絵文字に変換 ---
def weather_code_to_icon(code):
    if code in [0]:
        return "☀️ 晴れ"
    elif code in [1, 2]:
        return "🌤 晴れ/時々曇り"
    elif code in [3]:
        return "☁ 曇り"
    elif code in [45, 48]:
        return "🌫️ 霧"
    elif code in [51, 53, 55, 61, 63, 65, 80, 81, 82]:
        return "☔ 雨"
    elif code in [95, 96, 99]:
        return "⚡ 雷雨"
    else:
        return "🌧 雨/その他"


# --- 直近の気温連動型・水温推計ロジック ---
def estimate_water_temp(daily_temp_max):
    if not daily_temp_max:
        return None
    valid_temps = [t for t in daily_temp_max if t is not None]
    if not valid_temps:
        return None

    avg_temp = sum(valid_temps) / len(valid_temps)
    estimated_temp = 12.0 + (avg_temp - 5.0) * 0.65
    return round(max(8.0, min(29.0, estimated_temp)), 1)


# --- APIから気象＆海洋データ取得 ---
def fetch_weather_and_marine_data(lat, lon):
    weather_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&daily=weather_code,temperature_2m_max,temperature_2m_min,wind_speed_10m_max,wind_direction_10m_dominant&hourly=temperature_2m,wind_speed_10m,wind_direction_10m&past_days=3&timezone=Asia%2FTokyo"
    weather_res = requests.get(weather_url).json()

    marine_url = f"https://marine-api.open-meteo.com/v1/marine?latitude={lat}&longitude={lon}&daily=sea_water_temperature_max,wave_height_max&hourly=wave_height,wave_direction&timezone=Asia%2FTokyo"
    try:
        marine_res = requests.get(marine_url).json()
    except Exception:
        marine_res = {}

    return weather_res, marine_res


def geocode_location(location_name):
    url = f"https://geocoding-api.open-meteo.com/v1/search?name={location_name}&count=1&language=ja&format=json"
    res = requests.get(url).json()
    if "results" in res and len(res["results"]) > 0:
        loc = res["results"][0]
        return loc["latitude"], loc["longitude"], loc.get("name", location_name)
    return None, None, None


# --- Streamlit UI 構築 ---
st.set_page_config(
    page_title="天気予報＆海況ダッシュボード", layout="wide", page_icon="🎣"
)

if "presets" not in st.session_state:
    st.session_state["presets"] = load_presets()

if "current_lat" not in st.session_state:
    st.session_state["current_lat"] = 35.36
if "current_lon" not in st.session_state:
    st.session_state["current_lon"] = 132.75

# サイドバー設定
st.sidebar.header("📍 参照位置の設定")

preset_names = list(st.session_state["presets"].keys())
preset_choice = st.sidebar.selectbox("プリセットから選択", preset_names)

if preset_choice:
    coords = st.session_state["presets"][preset_choice]
    st.session_state["current_lat"] = coords[0]
    st.session_state["current_lon"] = coords[1]

st.sidebar.markdown("---")
st.sidebar.subheader("🔍 地名・スポット名で検索")
search_query = st.sidebar.text_input("地名を入力（例: 松江, 大社）")

if search_query:
    s_lat, s_lon, s_name = geocode_location(search_query)
    if s_lat is not None:
        st.session_state["current_lat"] = s_lat
        st.session_state["current_lon"] = s_lon
        st.sidebar.success(f"「{s_name}」の位置を取得しました")
    else:
        st.sidebar.error("該当する場所が見つかりませんでした")

st.sidebar.markdown("---")
st.sidebar.subheader("📋 座標ペースト入力（GoogleMap等）")
coord_paste = st.sidebar.text_input(
    "緯度, 経度 を貼付け",
    placeholder="例: 35.363775, 132.674290",
)

if coord_paste:
    try:
        parts = coord_paste.replace(" ", "").split(",")
        if len(parts) == 2:
            st.session_state["current_lat"] = float(parts[0])
            st.session_state["current_lon"] = float(parts[1])
            st.sidebar.success("座標を正常に読み込みました")
        else:
            st.sidebar.error("「緯度, 経度」の形式で入力してください")
    except ValueError:
        st.sidebar.error("数値の変換に失敗しました")

st.sidebar.markdown("---")
st.sidebar.subheader("⚙️ 座標直接調整")
lat = st.sidebar.number_input(
    "緯度 (Latitude)", value=float(st.session_state["current_lat"]), format="%.6f", key="input_lat"
)
lon = st.sidebar.number_input(
    "経度 (Longitude)", value=float(st.session_state["current_lon"]), format="%.6f", key="input_lon"
)

st.session_state["current_lat"] = lat
st.session_state["current_lon"] = lon

st.sidebar.markdown("---")
st.sidebar.subheader("💾 現在地をプリセットに追加")
new_preset_name = st.sidebar.text_input(
    "登録名（例: マイポイントA）", placeholder="スポット名を入力"
)
if st.sidebar.button("この場所をプリセットに保存"):
    if new_preset_name:
        st.session_state["presets"][new_preset_name] = [lat, lon]
        save_presets(st.session_state["presets"])
        st.sidebar.success(f"「{new_preset_name}」をプリセットに保存しました！")
        st.rerun()
    else:
        st.sidebar.warning("登録名を入力してください。")


# --- メインコンテンツ ---
st.title("🎣 天気予報＆海況ダッシュボード")
st.caption(f"現在の参照位置: **{preset_choice}** (緯度: {lat:.4f}, 経度: {lon:.4f})")

w_data, m_data = fetch_weather_and_marine_data(lat, lon)

if "daily" in w_data and "hourly" in w_data:
    daily_w = w_data["daily"]
    daily_m = m_data.get("daily", {})

    all_dates = daily_w["time"]
    jst_now = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=9))
    )
    today_str = jst_now.strftime("%Y-%m-%d")
    dates = [d for d in all_dates if d >= today_str][:7]

    est_water_temp = estimate_water_temp(daily_w.get("temperature_2m_max", []))

    st.subheader("🗓️ 向こう1週間の概況")

    st.markdown(
        """<style>
.horizontal-scroll-container {
    display: flex;
    flex-direction: row;
    overflow-x: auto;
    gap: 12px;
    padding-bottom: 12px;
    -webkit-overflow-scrolling: touch;
}
.horizontal-scroll-container::-webkit-scrollbar {
    height: 6px;
}
.horizontal-scroll-container::-webkit-scrollbar-thumb {
    background-color: #888;
    border-radius: 3px;
}
.metric-card-scroll {
    min-width: 175px;
    max-width: 185px;
    flex: 0 0 auto;
    background-color: #ffffff !important;
    color: #222222 !important;
    border-radius: 12px;
    padding: 12px;
    border: 1px solid #dcdcdc;
    box-shadow: 0 4px 6px rgba(0,0,0,0.1);
}
.metric-card-scroll * {
    color: #222222;
}
</style>""",
        unsafe_allow_html=True,
    )

    cards_html = []
    for idx, date_str in enumerate(dates):
        orig_idx = all_dates.index(date_str)
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
        display_date = dt.strftime("%m/%d (%a)")

        w_code = daily_w["weather_code"][orig_idx]
        w_icon = weather_code_to_icon(w_code)

        t_max = daily_w["temperature_2m_max"][orig_idx]
        t_min = daily_w["temperature_2m_min"][orig_idx]
        t_max_str = f"{round(t_max, 1)}℃" if t_max is not None else "--℃"
        t_min_str = f"{round(t_min, 1)}℃" if t_min is not None else "--℃"

        w_speed = round(daily_w["wind_speed_10m_max"][orig_idx] / 3.6, 1)
        w_deg = daily_w["wind_direction_10m_dominant"][orig_idx]
        w_arrow = degree_to_arrow(w_deg)

        water_temp_str = f"約{est_water_temp}℃ (推定)"
        if (
            "sea_water_temperature_max" in daily_m
            and daily_m["sea_water_temperature_max"] is not None
            and orig_idx < len(daily_m["sea_water_temperature_max"])
            and daily_m["sea_water_temperature_max"][orig_idx] is not None
        ):
            water_temp_str = (
                f"{round(daily_m['sea_water_temperature_max'][orig_idx], 1)}℃"
            )

        moon_8th, m_age = get_moon_phase(dt)
        tide_name = get_tide_name(m_age)
        high_tide, low_tide = get_tide_times(dt, lon)

        card = f'<div class="metric-card-scroll"><h4 style="margin:0; text-align:center; color:#0277bd !important; font-size:1.05em; font-weight:bold;">{display_date}</h4><p style="text-align:center; font-size:1em; margin:6px 0; color:#222222 !important;"><b>{w_icon}</b></p><p style="text-align:center; font-size:0.85em; margin:2px 0; color:#222222 !important;"><span style="color:#c62828;">最高 {t_max_str}</span> / <span style="color:#1565c0;">最低 {t_min_str}</span></p><hr style="margin:6px 0; border-color:#eee;"><p style="margin:4px 0; font-size:0.85em; color:#222222 !important;"><b>風:</b> <span style="color:#e65100 !important; font-weight:bold;">{w_arrow}</span> {w_speed} m/s</p><p style="margin:4px 0; font-size:0.85em; color:#222222 !important;">🌡 <b>水温:</b> {water_temp_str}</p><p style="margin:4px 0; font-size:0.85em; color:#222222 !important;">🌕 <b>月齢:</b> {moon_8th} <span style="background-color:#0288d1; color:#ffffff !important; padding:2px 6px; border-radius:4px; font-weight:bold; font-size:0.8em;">{tide_name}</span></p><p style="margin:4px 0; font-size:0.82em; color:#c62828 !important;">🔺 <b>満潮:</b> {high_tide}</p><p style="margin:4px 0; font-size:0.82em; color:#1565c0 !important;">🔻 <b>干潮:</b> {low_tide}</p></div>'
        cards_html.append(card)

    scroll_html = f'<div class="horizontal-scroll-container">{"".join(cards_html)}</div>'
    st.markdown(scroll_html, unsafe_allow_html=True)

    st.divider()

    st.subheader("📊 時間軸での詳細（風・潮位・波・気温）")

    selected_date_str = st.selectbox(
        "確認したい日付を選択してください",
        dates,
        format_func=lambda x: datetime.datetime.strptime(
            x, "%Y-%m-%d"
        ).strftime("%m/%d (%a)"),
    )

    hourly_w = w_data["hourly"]
    hourly_m = m_data.get("hourly", {})

    wave_h_list = hourly_m.get("wave_height", [None] * len(hourly_w["time"]))
    wave_d_list = hourly_m.get(
        "wave_direction", [None] * len(hourly_w["time"])
    )
    temp_h_list = hourly_w.get("temperature_2m", [None] * len(hourly_w["time"]))

    df_hourly = pd.DataFrame(
        {
            "time": hourly_w["time"],
            "temperature": temp_h_list,
            "wind_speed": [
                round(s / 3.6, 1) for s in hourly_w["wind_speed_10m"]
            ],
            "wind_dir": hourly_w["wind_direction_10m"],
            "wave_height": wave_h_list,
            "wave_dir": wave_d_list,
        }
    )

    df_selected = df_hourly[
        df_hourly["time"].str.startswith(selected_date_str)
    ].copy()
    df_selected["hour"] = df_selected["time"].apply(lambda x: x.split("T")[1])
    df_selected["wind_arrow"] = df_selected["wind_dir"].apply(degree_to_arrow)

    is_wave_estimated = False
    if df_selected["wave_height"].isnull().all():
        is_wave_estimated = True
        df_selected["wave_height"] = df_selected["wind_speed"].apply(
            lambda w: round(max(0.2, w * 0.12), 2)
        )
        df_selected["wave_arrow"] = df_selected["wind_arrow"]
    else:
        df_selected["wave_arrow"] = df_selected["wave_dir"].apply(
            degree_to_arrow
        )

    sel_dt = datetime.datetime.strptime(selected_date_str, "%Y-%m-%d")
    tide_data = get_tide_series(sel_dt, lon)
    df_selected["tide"] = tide_data

    # --- グラフ1: 風速＆潮位 ---
    st.markdown(
        f"##### 💨 {sel_dt.strftime('%m/%d')} の風速・潮位推移（上部矢印：風向）"
    )

    fig_wind = make_subplots(specs=[[{"secondary_y": True}]])

    fig_wind.add_trace(
        go.Scatter(
            x=df_selected["hour"],
            y=df_selected["wind_speed"],
            name="風速 (m/s)",
            line=dict(color="#2ca02c", width=3),
            mode="lines+markers",
        ),
        secondary_y=False,
    )

    fig_wind.add_trace(
        go.Scatter(
            x=df_selected["hour"],
            y=df_selected["tide"],
            name="潮位 (cm)",
            line=dict(color="#1f77b4", width=3, shape="spline"),
            mode="lines",
        ),
        secondary_y=True,
    )

    max_wind = (
        max(df_selected["wind_speed"])
        if max(df_selected["wind_speed"]) > 0
        else 5
    )
    for idx, row in df_selected.iterrows():
        fig_wind.add_annotation(
            x=row["hour"],
            y=max_wind * 1.1 + 0.3,
            text=row["wind_arrow"],
            showarrow=False,
            font=dict(size=16, color="#ff7f0e"),
            xref="x",
            yref="y1",
        )

    fig_wind.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#cccccc"),
        xaxis=dict(
            title="時刻",
            gridcolor="#333333",
            zerolinecolor="#333333",
            fixedrange=True,
        ),
        hovermode="x unified",
        legend=dict(
            orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1
        ),
        margin=dict(l=10, r=10, t=30, b=20),
        height=350,
    )
    fig_wind.update_yaxes(
        title_text="風速 (m/s)",
        secondary_y=False,
        gridcolor="#333333",
        zerolinecolor="#333333",
        fixedrange=True,
    )
    fig_wind.update_yaxes(
        title_text="潮位 (相対cm)",
        secondary_y=True,
        showgrid=False,
        fixedrange=True,
    )

    st.plotly_chart(
        fig_wind,
        use_container_width=True,
        config={"displayModeBar": False, "scrollZoom": False},
    )

    # --- グラフ2: 波高＆気温 ---
    title_wave = (
        f"🌊 {sel_dt.strftime('%m/%d')} の波高・気温推移（上部矢印：波向）"
    )
    if is_wave_estimated:
        title_wave += " ※波高は風速からの推定"
    st.markdown(f"##### {title_wave}")

    fig_wave = make_subplots(specs=[[{"secondary_y": True}]])

    fig_wave.add_trace(
        go.Bar(
            x=df_selected["hour"],
            y=df_selected["wave_height"],
            name="波高 (m)" if not is_wave_estimated else "波高 (推定 m)",
            marker_color="#17becf",
            opacity=0.75,
        ),
        secondary_y=False,
    )

    fig_wave.add_trace(
        go.Scatter(
            x=df_selected["hour"],
            y=df_selected["temperature"],
            name="気温 (℃)",
            line=dict(color="#ff9800", width=3),
            mode="lines+markers",
        ),
        secondary_y=True,
    )

    max_wave = max(df_selected["wave_height"])
    if max_wave == 0:
        max_wave = 1.0

    for idx, row in df_selected.iterrows():
        fig_wave.add_annotation(
            x=row["hour"],# --- 山陰（日本海側）向けにスケール・日周成分を調整した潮汐計算関数 ---
def get_tide_series(date_obj, lon):
    if isinstance(date_obj, datetime.date) and not isinstance(
        date_obj, datetime.datetime
    ):
        date_obj = datetime.datetime.combine(date_obj, datetime.time(0, 0))

    d = ephem.Date(date_obj)
    prev_nm = ephem.previous_new_moon(d)
    m_age = float(d - prev_nm)

    # 大潮〜小潮で振幅が変動（大潮付近で最大約35、小潮・長潮付近で最小約5）
    semidiurnal_amp = 20.0 + 15.0 * math.cos(2.0 * math.pi * m_age / 14.76)
    # 1日周期の成分を少し混ぜて日ごとの山谷の変化をつける
    diurnal_amp = 5.0 + 3.0 * math.cos(2.0 * math.pi * m_age / 14.76)

    tide_heights = []
    for hour in range(24):
        # 半日周潮（12.42時間周期）＋ 日周潮（24.84時間周期）
        lunar_phase_semi = ((hour + (lon / 15.0) - (m_age * 0.8)) % 12.42) / 12.42
        lunar_phase_diurn = ((hour + (lon / 15.0) - (m_age * 0.8)) % 24.84) / 24.84

        height = (
            semidiurnal_amp * math.cos(2.0 * math.pi * lunar_phase_semi)
            + diurnal_amp * math.cos(2.0 * math.pi * lunar_phase_diurn - 0.6)
        )
        tide_heights.append(round(height, 1))
    return tide_heights
            y=max_wave * 1.1 + 0.1,
            text=row["wave_arrow"],
            showarrow=False,
            font=dict(size=16, color="#ff7f0e"),
            xref="x",
            yref="y1",
        )

    fig_wave.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#cccccc", size=12),
        xaxis=dict(
            title="時刻",
            gridcolor="#333333",
            zerolinecolor="#333333",
            fixedrange=True,
        ),
        hovermode="x unified",
        legend=dict(
            orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1
        ),
        margin=dict(l=10, r=10, t=30, b=20),
        height=340,
    )
    fig_wave.update_yaxes(
        title_text="波高 (m)",
        secondary_y=False,
        gridcolor="#333333",
        zerolinecolor="#333333",
        fixedrange=True,
    )
    fig_wave.update_yaxes(
        title_text="気温 (℃)",
        secondary_y=True,
        showgrid=False,
        fixedrange=True,
    )

    st.plotly_chart(
        fig_wave,
        use_container_width=True,
        config={"displayModeBar": False, "scrollZoom": False},
    )

else:
    st.error("データの取得に失敗しました。")
