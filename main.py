import os
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from supabase import create_client, Client
from typing import Optional
from dotenv import load_dotenv

load_dotenv()

# ==============================================================================
# CONFIGURAÇÃO DO SUPABASE
# ==============================================================================
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# ==============================================================================
# APLICAÇÃO FASTAPI
# ==============================================================================
app = FastAPI(
    title="SOUFII - API Agrária",
    description="API de aptidão climática para cultivo de cevada no Brasil.",
    version="1.0.0",
)

# CORS — permite acesso do frontend Lovable (e qualquer origin em dev)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ==============================================================================
# ROTAS
# ==============================================================================

@app.get("/", tags=["Status"])
def status():
    """Verifica se a API está online."""
    return {
        "status": "online",
        "projeto": "SOUFII - Aptidão Agrária",
        "versao": "1.0.0",
    }


@app.get("/municipios/aptos", tags=["Municípios"])
def municipios_aptos(uf: Optional[str] = Query(default=None, description="Filtrar por UF (ex: PR, SP, MG)")):
    """
    Retorna municípios com apto_geral = true.
    Aceita filtro opcional por UF via query param: /municipios/aptos?uf=PR
    """
    try:
        query = (
            supabase.table("municipios_aptidao")
            .select("codigo_ibge, nome_municipio, uf, altitude, temp_media_anual, precipitacao_acumulada_anual, score_aptidao, apto_geral")
            .eq("apto_geral", True)
            .order("score_aptidao", desc=True)
        )

        if uf:
            query = query.eq("uf", uf.upper())

        resultado = query.execute()

        return {
            "total": len(resultado.data),
            "filtro_uf": uf.upper() if uf else None,
            "municipios": resultado.data,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/municipios/mapa", tags=["Municípios"])
def municipios_mapa():
    """
    Retorna todos os municípios com coordenadas e dados de aptidão.
    Usado para renderizar o mapa interativo e o simulador de cenários.
    """
    try:
        resultado = (
            supabase.table("municipios_aptidao")
            .select(
                "codigo_ibge, nome_municipio, uf, lat, lon, altitude, "
                "tipo_solo, pct_argila, tipo_solo_zarc, "
                "temp_media_anual, precipitacao_acumulada_anual, "
                "risco_geada_pct, chuva_colheita_mm, "
                "apto_geral, score_aptidao"
            )
            .execute()
        )
        return {
            "total": len(resultado.data),
            "municipios": resultado.data,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/sazonalidade/{codigo_ibge}", tags=["Sazonalidade"])
def sazonalidade(codigo_ibge: str):
    """
    Retorna os 12 meses de dados climáticos e aptidão mensal de um município.
    Usado para montar o calendário de plantio.
    """
    try:
        # Dados do município
        mun = (
            supabase.table("municipios_aptidao")
            .select("codigo_ibge, nome_municipio, uf, score_aptidao, apto_geral")
            .eq("codigo_ibge", codigo_ibge)
            .maybe_single()
            .execute()
        )

        if mun.data is None:
            raise HTTPException(
                status_code=404,
                detail=f"Município com código IBGE '{codigo_ibge}' não encontrado.",
            )

        # Dados de sazonalidade mensal
        sazon = (
            supabase.table("sazonalidade_mensal")
            .select("mes, temp_media, precipitacao, apto_no_mes")
            .eq("codigo_ibge", codigo_ibge)
            .order("mes")
            .execute()
        )

        return {
            "municipio": mun.data,
            "calendario": sazon.data,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
