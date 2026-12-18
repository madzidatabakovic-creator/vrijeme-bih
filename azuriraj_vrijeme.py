import csv
import io
import json
import os
import ssl
import time
import urllib.request
from datetime import date, timedelta

# Lokacije (naziv: (lat, lon))
LOKACIJE = {
    "Sarajevo":   (43.8563, 18.4131),
    "Mostar":     (43.3438, 17.8078),
    "Tuzla":      (44.5384, 18.6671),
    "Zenica":     (44.2017, 17.9040),
    "Bihać":      (44.8120, 15.8686),
    "Bjelašnica": (43.7042, 18.2567),
    "Prenj":      (43.5417, 17.9056),
    "Konjic":     (43.6513, 17.9608),
}

# Aerodromske METAR stanice za stvarna mjerenja magle/smoga i vidljivosti
METAR_STANICE = {
    "Sarajevo": "LQSA",
    "Tuzla":    "LQTZ",
    "Mostar":   "LQMO",
}

BAZA_JSON = "baza_vremena.json"
PODACI_JS = "podaci.js"

HOURLY_COMMON = "temperature_2m,cloud_cover,sunshine_duration,wind_speed_10m,weather_code,rain,snowfall,snow_depth"
HOURLY_ARCHIVE = HOURLY_COMMON + ",soil_moisture_0_to_7cm,soil_moisture_7_to_28cm"
HOURLY_FORECAST = HOURLY_COMMON + ",soil_moisture_3_to_9cm,soil_moisture_9_to_27cm"

DAILY_VARS = "weather_code,temperature_2m_max,temperature_2m_min,temperature_2m_mean,sunshine_duration,daylight_duration,rain_sum,snowfall_sum,wind_speed_10m_max"


def fetch_text(url):
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_json(url):
    return json.loads(fetch_text(url))


def fetch_metar(station, start_dt, end_dt_exclusive):
    """
    Preuzima stvarne METAR podatke (vidljivost i šifre vremena) sa Iowa Environmental Mesonet.
    Vraća rječnik: { 'YYYY-MM-DDTHH:00': (min_vis_km, wx_code_str) }
    """
    url = (
        f"https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?"
        f"station={station}&data=vsby&data=wxcodes"
        f"&year1={start_dt.year}&month1={start_dt.month}&day1={start_dt.day}"
        f"&year2={end_dt_exclusive.year}&month2={end_dt_exclusive.month}&day2={end_dt_exclusive.day}"
        f"&tz=Europe%2FSarajevo&format=onlycomma&latlon=no&elev=no"
        f"&missing=M&trace=T&direct=no&report_type=3&report_type=4"
    )
    text = fetch_text(url)
    reader = csv.DictReader(io.StringIO(text))

    # Prioritet šifri za maglu/smog
    priority = ["FZFG", "FG", "FU", "HZ", "BR"]
    metar_map = {}

    for row in reader:
        valid = row.get("valid", "")
        if len(valid) < 13:
            continue
        hour_key = f"{valid[:10]}T{valid[11:13]}:00"

        # Vidljivost (u miljama -> km)
        vsby_raw = row.get("vsby", "M")
        vis_km = None
        if vsby_raw and vsby_raw != "M":
            try:
                vis_km = round(float(vsby_raw) * 1.60934, 1)
            except ValueError:
                pass

        # Šifre vremena (npr. "FZFG", "FG", "BR", "HZ")
        wx_raw = row.get("wxcodes", "M")
        wx_found = ""
        if wx_raw and wx_raw != "M":
            for p in priority:
                if p in wx_raw:
                    wx_found = p
                    break

        prev_vis, prev_wx = metar_map.get(hour_key, (None, ""))
        if vis_km is not None:
            new_vis = vis_km if prev_vis is None else min(prev_vis, vis_km)
        else:
            new_vis = prev_vis

        # Zadrži jaču šifru magle/smoga ako je u istom satu bilo više mjerenja (svakih 30 min)
        new_wx = prev_wx
        if wx_found:
            if not prev_wx or priority.index(wx_found) < priority.index(prev_wx):
                new_wx = wx_found

        metar_map[hour_key] = (new_vis, new_wx)

    return metar_map


def parse_api_data(data, max_date_str, metar_map, is_archive=True):
    """Pretvara Open-Meteo JSON + METAR u kompaktan rječnik po datumima."""
    rezultat = {}
    daily = data.get("daily", {})
    hourly = data.get("hourly", {})

    d_times = daily.get("time", [])
    h_times = hourly.get("time", [])
    n_h = len(h_times)

    sm1_key = "soil_moisture_0_to_7cm" if is_archive else "soil_moisture_3_to_9cm"
    sm2_key = "soil_moisture_7_to_28cm" if is_archive else "soil_moisture_9_to_27cm"

    sm1_arr = hourly.get(sm1_key, [None] * n_h)
    sm2_arr = hourly.get(sm2_key, [None] * n_h)
    sd_arr = hourly.get("snow_depth", [0] * n_h)
    rain_arr = hourly.get("rain", [0] * n_h)
    snow_arr = hourly.get("snowfall", [0] * n_h)

    hourly_by_day = {}
    for i, t in enumerate(h_times):
        dan = t[:10]
        if dan > max_date_str:
            continue
        sat = int(t[11:13])
        sun_sec = hourly["sunshine_duration"][i] or 0
        sun_pct = round(min(100, (sun_sec / 3600.0) * 100))
        sd_cm = round((sd_arr[i] or 0) * 100, 1)
        sm1 = round(sm1_arr[i] * 100, 1) if sm1_arr[i] is not None else None
        sm2 = round(sm2_arr[i] * 100, 1) if sm2_arr[i] is not None else None
        vis_km, m_wx = metar_map.get(t, (None, ""))

        # Format satnog zapisa:
        # [0:sat, 1:temp, 2:sun%, 3:cloud%, 4:wind, 5:wmo, 6:rain_mm, 7:snow_cm,
        #  8:vis_km, 9:snow_depth_cm, 10:sm_top%, 11:sm_deep%, 12:metar_wx]
        hourly_by_day.setdefault(dan, []).append([
            sat,
            round(hourly["temperature_2m"][i], 1) if hourly["temperature_2m"][i] is not None else None,
            sun_pct,
            hourly["cloud_cover"][i] if hourly["cloud_cover"][i] is not None else 0,
            round(hourly["wind_speed_10m"][i], 1) if hourly["wind_speed_10m"][i] is not None else 0,
            hourly["weather_code"][i] if hourly["weather_code"][i] is not None else 0,
            round(rain_arr[i] or 0, 1),
            round(snow_arr[i] or 0, 1),
            vis_km,
            sd_cm,
            sm1,
            sm2,
            m_wx,
        ])

    for i, dan in enumerate(d_times):
        if dan > max_date_str:
            continue
        sun_d = daily["sunshine_duration"][i] or 0
        day_d = daily["daylight_duration"][i] or 1
        sun_pct_day = round(min(100, (sun_d / day_d) * 100))

        t_max = daily["temperature_2m_max"][i]
        t_min = daily["temperature_2m_min"][i]
        t_mean = daily["temperature_2m_mean"][i]
        if t_mean is None and t_max is not None and t_min is not None:
            t_mean = (t_max + t_min) / 2

        hrs = hourly_by_day.get(dan, [])
        vis_vals = [x[8] for x in hrs if x[8] is not None]
        sd_max = max((x[9] for x in hrs), default=0)
        sm1_vals = [x[10] for x in hrs if x[10] is not None]
        sm2_vals = [x[11] for x in hrs if x[11] is not None]

        rezultat[dan] = {
            "c": daily["weather_code"][i] if daily["weather_code"][i] is not None else 0,
            "max": round(t_max, 1) if t_max is not None else None,
            "min": round(t_min, 1) if t_min is not None else None,
            "avg": round(t_mean, 1) if t_mean is not None else None,
            "sun": sun_pct_day,
            "rain": round(daily.get("rain_sum", [0]*len(d_times))[i] or 0, 1),
            "snow": round(daily.get("snowfall_sum", [0]*len(d_times))[i] or 0, 1),
            "wind": round(daily["wind_speed_10m_max"][i] or 0, 1),
            "vis": min(vis_vals) if vis_vals else None,
            "sd": sd_max,
            "sm1": round(sum(sm1_vals) / len(sm1_vals), 1) if sm1_vals else None,
            "sm2": round(sum(sm2_vals) / len(sm2_vals), 1) if sm2_vals else None,
            "h": hrs,
        }
    return rezultat


def azuriraj():
    danas = date.today()
    juce = danas - timedelta(days=1)
    juce_str = juce.isoformat()
    prije_2_god_dt = juce - timedelta(days=730)
    prije_2_god = prije_2_god_dt.isoformat()

    if os.path.exists(BAZA_JSON):
        with open(BAZA_JSON, "r", encoding="utf-8") as f:
            baza = json.load(f)
        prvo_punjenje = False
    else:
        baza = {}
        prvo_punjenje = True

    for grad, (lat, lon) in LOKACIJE.items():
        print(f"Preuzimam podatke za: {grad}...")
        grad_baza = baza.get(grad, {})

        archive_end = (juce - timedelta(days=5)).isoformat()
        if prvo_punjenje or not grad_baza:
            start_dt = prije_2_god_dt
        else:
            start_dt = juce - timedelta(days=14)
        start_str = start_dt.isoformat()

        # 0. Stvarni METAR podaci za Sarajevo, Tuzlu i Mostar
        metar_map = {}
        if grad in METAR_STANICE:
            try:
                print(f"  -> METAR stanica {METAR_STANICE[grad]}...")
                metar_map = fetch_metar(METAR_STANICE[grad], start_dt, danas)
            except Exception as e:
                print(f"  Upozorenje (METAR {grad}): {e}")
            time.sleep(0.3)

        # 1. Arhivski meteo podaci (ERA5)
        url_archive = (
            f"https://archive-api.open-meteo.com/v1/archive?"
            f"latitude={lat}&longitude={lon}&start_date={start_str}&end_date={archive_end}"
            f"&hourly={HOURLY_ARCHIVE}&daily={DAILY_VARS}&timezone=Europe%2FSarajevo"
        )
        try:
            data_arch = fetch_json(url_archive)
            grad_baza.update(parse_api_data(data_arch, archive_end, metar_map, is_archive=True))
        except Exception as e:
            print(f"  Upozorenje (arhiva {grad}): {e}")

        time.sleep(0.3)

        # 2. Nedavni dani (uključujući jučerašnji dan)
        url_recent = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={lat}&longitude={lon}&past_days=7&forecast_days=1"
            f"&hourly={HOURLY_FORECAST}&daily={DAILY_VARS}&timezone=Europe%2FSarajevo"
        )
        try:
            data_rec = fetch_json(url_recent)
            rec_parsed = parse_api_data(data_rec, juce_str, metar_map, is_archive=False)
            for d, val in rec_parsed.items():
                if d > archive_end:
                    grad_baza[d] = val
        except Exception as e:
            print(f"  Upozorenje (nedavni dani {grad}): {e}")

        grad_baza = {k: v for k, v in sorted(grad_baza.items()) if k >= prije_2_god}
        baza[grad] = grad_baza
        time.sleep(0.3)

    with open(BAZA_JSON, "w", encoding="utf-8") as f:
        json.dump(baza, f, ensure_ascii=False)

    with open(PODACI_JS, "w", encoding="utf-8") as f:
        f.write("window.WEATHER_DATA = ")
        json.dump(baza, f, ensure_ascii=False)
        f.write(";")

    print(f"\nGotovo! Baza je ažurirana zaključno sa {juce_str}.")


if __name__ == "__main__":
    azuriraj()