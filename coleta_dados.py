import time
import json
import os
import pandas as pd
import requests
from datetime import datetime, timedelta
from supabase import create_client, Client
from dotenv import load_dotenv

load_dotenv()

def requisicao_com_retry(url, params=None, tentativas=5, timeout=30):
    """GET com retry: 3 tentativas para erros de rede, pausa fixa de 60s para rate limit (429)."""
    erros_rede = 0
    for _ in range(tentativas):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                print(f"\n  [rate limit] aguardando 60s...", end=" ", flush=True)
                time.sleep(60)
                continue
            return r
        except requests.exceptions.RequestException:
            erros_rede += 1
            if erros_rede < 3:
                time.sleep(5 * erros_rede)
            else:
                return None
    return None

# ==============================================================================
# CONFIGURAÇÃO DO SUPABASE
# ==============================================================================
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

CHECKPOINT_FILE = "checkpoint_processados.json"
SLEEP_ENTRE_CIDADES = 3.0

# ==============================================================================
# CHECKPOINT
# ==============================================================================
def carregar_checkpoint():
    if os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()

def salvar_checkpoint(processados):
    with open(CHECKPOINT_FILE, "w", encoding="utf-8") as f:
        json.dump(list(processados), f)

# ==============================================================================
# 1. MUNICÍPIOS (API IBGE)
# ==============================================================================
def buscar_municipios_ibge():
    print("Buscando lista completa de municípios do IBGE...")
    url = "https://servicodados.ibge.gov.br/api/v1/localidades/municipios"
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    municipios = []
    for m in response.json():
        try:
            uf = m["microrregiao"]["mesorregiao"]["UF"]["sigla"]
        except (TypeError, KeyError):
            uf = m.get("regiao-imediata", {}).get("regiao-intermediaria", {}).get("UF", {}).get("sigla", "??")
        municipios.append({
            "codigo_ibge": str(m["id"]),
            "nome_municipio": m["nome"],
            "uf": uf,
        })
    print(f"{len(municipios)} municípios encontrados.")
    return municipios

# ==============================================================================
# 2. COORDENADAS E ALTITUDE (Open-Meteo Geocoding)
# ==============================================================================
def buscar_coordenadas(nome):
    url = "https://geocoding-api.open-meteo.com/v1/search"
    params = {"name": nome, "count": 10, "language": "pt", "format": "json"}
    response = requisicao_com_retry(url, params=params, timeout=15)
    if response is None or response.status_code != 200:
        return None
    for r in response.json().get("results", []):
        if r.get("country_code") == "BR":
            return {
                "lat": r["latitude"],
                "lon": r["longitude"],
                "altitude": float(r.get("elevation") or 0),
            }
    return None

# ==============================================================================
# 3. SOLO — SoilGrids v2.0 Properties API
# Teor de argila (0-20cm) → Classificação ZARC para Cevada
#   Tipo 1: argila < 15%  — arenoso, não recomendado
#   Tipo 2: 15–35%        — textura média
#   Tipo 3: > 35%         — argiloso, ideal para cevada
# ==============================================================================
def buscar_solo_zarc(lat, lon):
    url = "https://rest.isric.org/soilgrids/v2.0/properties/query"
    params = {
        "lon": round(lon, 4),
        "lat": round(lat, 4),
        "property": "clay",
        "depth": "0-20cm",
        "value": "mean",
    }
    response = requisicao_com_retry(url, params=params, timeout=30)
    if response is None or response.status_code != 200:
        return None, None, "Não informado"
    try:
        layers = response.json()["properties"]["layers"]
        valor_raw = layers[0]["depths"][0]["values"]["mean"]
        if valor_raw is None:
            return None, None, "Não informado"
        pct_argila = round(valor_raw / 10.0, 1)  # g/kg → %
        if pct_argila < 15.0:
            return pct_argila, 1, "Tipo 1 - Arenoso"
        elif pct_argila <= 35.0:
            return pct_argila, 2, "Tipo 2 - Textura Média"
        else:
            return pct_argila, 3, "Tipo 3 - Argiloso"
    except Exception:
        return None, None, "Não informado"

# ==============================================================================
# 4. CLIMA — NASA POWER API (histórico mensal 1993–2024, ~30 anos)
# Parâmetros:
#   T2M        — temperatura média diária média mensal (°C)
#   T2M_MIN    — temperatura mínima diária média mensal (°C)
#   PRECTOTCORR — precipitação mensal acumulada (mm)
# ==============================================================================
def buscar_clima_nasa_power(lat, lon):
    url = "https://power.larc.nasa.gov/api/temporal/monthly/point"
    params = {
        "parameters": "T2M_MIN,T2M,PRECTOTCORR",
        "community": "ag",
        "longitude": lon,
        "latitude": lat,
        "start": "1993",
        "end": "2024",
        "format": "JSON",
    }
    response = requisicao_com_retry(url, params=params, timeout=60)
    if response is None or response.status_code != 200:
        return None
    try:
        param_data = response.json()["properties"]["parameter"]
        # Filtra apenas chaves YYYYMM válidas (remove "ANN" e mês 13 = média anual da NASA POWER)
        dates = [k for k in param_data["T2M"].keys()
                 if len(k) == 6 and k.isdigit() and 1 <= int(k[4:]) <= 12]
        df = pd.DataFrame(
            {col: {k: param_data[col][k] for k in dates}
             for col in ["T2M", "T2M_MIN", "PRECTOTCORR"]}
        )
        df.index = pd.to_datetime(df.index, format="%Y%m")
        df = df.replace(-999.0, pd.NA).dropna()
        df["mes"] = df.index.month
        return df
    except Exception:
        return None

# ==============================================================================
# 5. CRITÉRIOS DE APTIDÃO — ZARC/EMBRAPA para Cevada
#
#   Solo    : Tipo 2 ou 3 (argila ≥ 15%)
#   Temp    : 10–22°C (média anual)
#   Chuva   : 400–1200mm (acumulado anual)
#   Altitude: > 800m
#   Geada   : < 30% dos meses Jul/Ago com T_min ≤ 2°C (risco no espigamento)
#   Colheita: < 250mm acumulado médio em Out/Nov (risco de germinação na espiga)
# ==============================================================================
def calcular_aptidao(temp_anual, chuva_anual, altitude, tipo_zarc, risco_geada_pct, chuva_colheita_mm):
    apto_solo     = tipo_zarc is not None and tipo_zarc >= 2
    apto_temp     = 10.0 <= temp_anual <= 22.0
    apto_chuva    = 400.0 <= chuva_anual <= 1200.0
    apto_alt      = altitude > 800.0
    apto_geada    = risco_geada_pct < 30.0
    apto_colheita = chuva_colheita_mm is not None and chuva_colheita_mm < 250.0

    criterios  = [apto_solo, apto_temp, apto_chuva, apto_alt, apto_geada, apto_colheita]
    apto_final = all(criterios)
    score      = int(round(sum(criterios) / len(criterios) * 100))
    return apto_final, score

# ==============================================================================
# 6. PROCESSAR E SALVAR UM MUNICÍPIO NO SUPABASE
# ==============================================================================
def processar_municipio(municipio):
    cod_ibge = municipio["codigo_ibge"]
    nome     = municipio["nome_municipio"]
    uf       = municipio["uf"]

    # Coordenadas
    coords = buscar_coordenadas(nome)
    if coords is None:
        return False, "coordenadas não encontradas"
    lat, lon, altitude = coords["lat"], coords["lon"], coords["altitude"]

    # Solo ZARC (SoilGrids — teor de argila)
    pct_argila, tipo_zarc, nome_solo = buscar_solo_zarc(lat, lon)

    # Clima histórico (NASA POWER — 30 anos mensais)
    df_clima = buscar_clima_nasa_power(lat, lon)
    if df_clima is None:
        return False, "erro na NASA POWER API"

    # Médias mensais
    medias = df_clima.groupby("mes").agg(
        T2M=("T2M", "mean"),
        T2M_MIN=("T2M_MIN", "mean"),
        PRECTOTCORR=("PRECTOTCORR", "mean"),
    ).reset_index()

    temp_anual_media  = float(medias["T2M"].mean())
    chuva_anual_media = float(medias["PRECTOTCORR"].sum())

    # Risco de geada: % dos meses Jul/Ago em que T_min médio ≤ 2°C
    meses_jul_ago  = df_clima[df_clima["mes"].isin([7, 8])]
    total_jul_ago  = len(meses_jul_ago)
    meses_c_geada  = meses_jul_ago[meses_jul_ago["T2M_MIN"] <= 2.0].shape[0]
    risco_geada_pct = round((meses_c_geada / total_jul_ago * 100), 1) if total_jul_ago > 0 else 0.0

    # Chuva na colheita: média anual acumulada Out+Nov
    df_out_nov = df_clima[df_clima["mes"].isin([10, 11])]
    if len(df_out_nov) > 0:
        chuva_colheita_mm = round(
            df_out_nov.groupby(df_out_nov.index.year)["PRECTOTCORR"].sum().mean(), 1
        )
    else:
        chuva_colheita_mm = None

    # Aptidão final
    apto_geral, score_final = calcular_aptidao(
        temp_anual_media, chuva_anual_media, altitude,
        tipo_zarc, risco_geada_pct, chuva_colheita_mm or 0.0,
    )

    # Upsert tabela principal
    supabase.table("municipios_aptidao").upsert({
        "codigo_ibge":                  cod_ibge,
        "nome_municipio":               nome,
        "uf":                           uf,
        "lat":                          float(lat),
        "lon":                          float(lon),
        "altitude":                     float(altitude),
        "tipo_solo":                    nome_solo,
        "pct_argila":                   float(pct_argila) if pct_argila is not None else None,
        "tipo_solo_zarc":               int(tipo_zarc) if tipo_zarc is not None else None,
        "temp_media_anual":             float(round(temp_anual_media, 2)),
        "precipitacao_acumulada_anual": float(round(chuva_anual_media, 2)),
        "risco_geada_pct":              float(risco_geada_pct),
        "chuva_colheita_mm":            float(chuva_colheita_mm) if chuva_colheita_mm is not None else None,
        "apto_geral":                   bool(apto_geral),
        "score_aptidao":                int(score_final),
    }, on_conflict="codigo_ibge").execute()

    # Upsert sazonalidade mensal (12 registros, agora com temp_min)
    registros = []
    for _, linha in medias.iterrows():
        registros.append({
            "codigo_ibge":  cod_ibge,
            "mes":          int(linha["mes"]),
            "temp_media":   float(round(linha["T2M"], 2)),
            "temp_min":     float(round(linha["T2M_MIN"], 2)),
            "precipitacao": float(round(linha["PRECTOTCORR"], 2)),
            "apto_no_mes":  bool(10.0 <= linha["T2M"] <= 22.0),
        })
    supabase.table("sazonalidade_mensal").upsert(
        registros, on_conflict="codigo_ibge,mes"
    ).execute()

    return True, (
        f"score {score_final}/100 | apto: {apto_geral} | "
        f"{nome_solo} ({pct_argila}% argila) | "
        f"geada: {risco_geada_pct}% | colheita: {chuva_colheita_mm}mm"
    )

# ==============================================================================
# 7. LOOP PRINCIPAL
# ==============================================================================
municipios  = buscar_municipios_ibge()
total       = len(municipios)
processados = carregar_checkpoint()
pendentes   = [m for m in municipios if m["codigo_ibge"] not in processados]

print(f"Já processados anteriormente: {len(processados)}")
print(f"Pendentes nesta execução:     {len(pendentes)}")
print(f"Tempo estimado:               ~{len(pendentes) * SLEEP_ENTRE_CIDADES / 60:.0f} min (sem contar chamadas de API)\n")

erros  = []
inicio = datetime.now()

for i, municipio in enumerate(pendentes, start=1):
    nome = municipio["nome_municipio"]
    uf   = municipio["uf"]
    idx  = len(processados) + i

    print(f"[{idx}/{total}] {nome}/{uf} ...", end=" ", flush=True)

    try:
        sucesso, msg = processar_municipio(municipio)
    except Exception as e:
        sucesso, msg = False, str(e)

    if sucesso:
        print(f"OK ({msg})")
        processados.add(municipio["codigo_ibge"])
        salvar_checkpoint(processados)
    else:
        print(f"ERRO ({msg})")
        erros.append(f"{nome}/{uf}: {msg}")

    if i % 50 == 0:
        elapsed   = (datetime.now() - inicio).total_seconds()
        taxa      = i / elapsed
        restantes = len(pendentes) - i
        eta       = timedelta(seconds=int(restantes / taxa)) if taxa > 0 else "?"
        print(f"\n  >> {len(processados)}/{total} total | ETA: {eta}\n")

    if i < len(pendentes):
        time.sleep(SLEEP_ENTRE_CIDADES)

salvar_checkpoint(processados)
print("\n" + "=" * 60)
print(f"Concluído: {len(processados)}/{total} municípios no Supabase.")
if erros:
    print(f"Erros ({len(erros)}):")
    for e in erros[:30]:
        print(f"  - {e}")
    if len(erros) > 30:
        print(f"  ... e mais {len(erros) - 30} erros.")
