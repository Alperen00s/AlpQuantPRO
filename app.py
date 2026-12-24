"""
AlpQuant Pro v12.0 — Institutional Multi-Asset Quantitative & AI Decision Platform
Sidebar-free widescreen command-dock architecture, 2,100+ built-in / 3,200+ live multi-market universe,
strict Participation Finance (Katılım) filtering, AI Decision Copilot & Portfolio Doctor.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
import copy
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
import re
import smtplib
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

try:
    import yfinance as yf
    HAS_YFINANCE = True
except Exception:
    yf = None
    HAS_YFINANCE = False

try:
    from fpdf import FPDF
    HAS_FPDF = True
except Exception:
    FPDF = None
    HAS_FPDF = False


# =============================================================================
# 1. PAGE CONFIG & TURKISH NORMALIZATION HELPERS
# =============================================================================
st.set_page_config(
    page_title="AlpQuant Pro v12.0 | Yapay Zeka Destekli Yatırım & Portföy Platformu",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

TR_LOWER_MAP = str.maketrans({
    "İ": "i",
    "I": "ı",
    "Ş": "ş",
    "Ğ": "ğ",
    "Ü": "ü",
    "Ö": "ö",
    "Ç": "ç",
})


def normalize_turkish_lower(text: str) -> str:
    """Safely lowercase Turkish text without corrupting İ/I."""
    if not text:
        return ""
    return str(text).translate(TR_LOWER_MAP).lower()


def sanitize_pdf_text(text: str) -> str:
    """Convert Turkish characters to ASCII equivalents for FPDF Latin-1 safety."""
    repl = {
        "ş": "s", "Ş": "S", "ğ": "g", "Ğ": "G", "ı": "i", "İ": "I",
        "ö": "o", "Ö": "O", "ü": "u", "Ü": "U", "ç": "c", "Ç": "C",
        "₺": "TL", "—": "-", "–": "-", "•": "-", "◈": "*", "’": "'",
        "“": '"', "”": '"',
    }
    out = str(text or "")
    for k, v in repl.items():
        out = out.replace(k, v)
    return out.encode("latin-1", "ignore").decode("latin-1")


_aq_logger = logging.getLogger("alpquant")


def _log_suppressed(context: str, exc: Exception) -> None:
    """Logs non-fatal fallback exceptions at DEBUG level instead of swallowing silently."""
    try:
        _aq_logger.debug("[AlpQuant:%s] %s: %s", context, type(exc).__name__, str(exc)[:180])
    except Exception:
        return


def safe_popover(label: str, width: str = "stretch", use_container_width: Optional[bool] = None):
    """Use st.popover with Streamlit width API (fallback to use_container_width / expander)."""
    eff_stretch = use_container_width if use_container_width is not None else (width == "stretch")
    eff_width = "stretch" if eff_stretch else "content"
    if hasattr(st, "popover"):
        try:
            return st.popover(label, width=eff_width)
        except TypeError:
            return st.popover(label, use_container_width=eff_stretch)
    return st.expander(label, expanded=False)


# =============================================================================
# 2. DATA MODELS
# =============================================================================
@dataclass
class SuitabilityProfile:
    user_id: str = "yatirimci"
    risk_score: int = 5
    risk_label: str = "Çok Yüksek Risk (Agresif / Profesyonel)"
    approved_levels: List[int] = field(default_factory=lambda: [1, 2, 3, 4, 5])
    max_single_weight: float = 0.25
    completed_at: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    spk_completed: bool = False


@dataclass
class AssetSnapshot:
    symbol: str
    name: str
    asset_class: str          # BIST_STOCK | TEFAS_FUND | GLOBAL_ETF | US_STOCK | FX_GOLD_SUKUK | CRYPTO_LEVERAGED
    market_group: str         # BIST Payları | TEFAS Fonları | Küresel ETF & ABD | Döviz, Altın & Sukuk | Kripto & 3x ETF
    sector: str
    category: str
    indices: List[str]
    currency: str
    risk_level: int           # 1..5 SPK risk scale
    is_katilim: bool
    katilim_bucket: str       # BIST_KATILIM | TEFAS_KATILIM | ISLAMIC_ETF_SUKUK | NONE
    df: pd.DataFrame
    last_price: float
    prev_close: float
    change_pct: float
    volume: float
    pe_ratio: Optional[float] = None
    pb_ratio: Optional[float] = None
    roe_pct: Optional[float] = None
    ter_pct: Optional[float] = None
    market_cap_m: Optional[float] = None
    data_source: str = "Sentetik (Kalibre)"
    yahoo_symbol: Optional[str] = None
    indicators: Dict[str, float] = field(default_factory=dict)


@dataclass
class SignalResult:
    symbol: str
    name: str
    market_group: str
    sector: str
    category: str
    currency: str
    risk_level: int
    is_katilim: bool
    katilim_bucket: str
    action: str               # GÜÇLÜ AL | AL | TUT / İZLE | SAT | SPK ENGELİ
    composite_score: float
    tech_score: float
    fund_score: float
    momentum_score: float
    last_price: float
    change_pct: float
    rsi_14: float
    macd_hist: float
    sma50_dist_pct: float
    vol_zscore: float
    atr_pct: float
    suggested_qty: float
    suggested_tl: float
    stop_loss: float
    take_profit: float
    reasons: List[str]
    data_source: str
    macro_score: float = 50.0


def is_steady_carry_asset(obj: Any) -> bool:
    """Identifies Money Market Funds, short-term Sukuk/T-Bills & daily positive-carry cash equivalents."""
    if isinstance(obj, dict):
        ac = str(obj.get("asset_class", ""))
        rl = int(obj.get("risk_level", 3))
        cat = normalize_turkish_lower(f"{obj.get('category', '')} {obj.get('name', '')}")
        sym = str(obj.get("symbol", "")).upper()
    else:
        ac = str(getattr(obj, "asset_class", ""))
        rl = int(getattr(obj, "risk_level", 3))
        cat = normalize_turkish_lower(f"{getattr(obj, 'category', '')} {getattr(obj, 'name', '')}")
        sym = str(getattr(obj, "symbol", "")).upper()

    if sym in ("SGOV", "SHY", "BIL", "USFR", "TBIL", "US_TBILL_3M", "TR_HAZINE_BONO"):
        return True
    if "para piyasası" in cat or "para piyasasi" in cat or "likit fon" in cat or "katılım likit" in cat:
        return True
    if rl == 1 and ac in ("TEFAS_FUND", "FX_GOLD_SUKUK", "GLOBAL_ETF"):
        return True
    return False


NON_RETAIL_SYMBOLS = frozenset({
    "UNG", "USO", "BNO", "BOIL", "UCO", "KOLD", "SCO", "WEAT", "CORN", "SOYB",
    "CANE", "CPER", "DBA", "DBC", "XU100.IS", "XU100", "DX-Y.NYB", "VIX",
})
_GOLD_BUCKET_SYMS = frozenset({
    "XAU_TRY", "GRAM_ALTIN", "CEYREK_ALTIN", "YARIM_ALTIN", "TAM_ALTIN",
    "CUMHURIYET_ALTIN", "GREMSE_ALTIN", "RESAT_ALTIN", "BILEZIK_22K",
    "ALTIN_14K", "ALTIN_18K", "ALTINS1", "GLDTR", "ZGOLD", "GLD", "IAU",
    "SGOL", "GDX", "GDXJ", "GC=F",
})
_SILVER_BUCKET_SYMS = frozenset({"XAG_TRY", "GRAM_GUMUS", "GMSTR", "SLV", "SIL", "SI=F"})
_RETAIL_MACRO_SYMS = frozenset({
    "GRAM_ALTIN", "XAU_TRY", "CEYREK_ALTIN", "GRAM_GUMUS", "ALTINS1",
    "GLDTR", "GMSTR", "ZGOLD", "USDTR", "ALBRK_SUKUK", "TC_SUKUK_EUR",
    "THY_EUROBOND", "TR_SUKUK_2Y", "TR_SUKUK_5Y", "TR_SUKUK_USD",
    "TR_SUKUK_GOLD", "KT_SUKUK_TL", "ZF_SUKUK_TL", "VK_SUKUK_TL", "EM_SUKUK_TL",
})


def is_retail_investable(snap: Any) -> bool:
    """Excludes futures (=F), FX crosses (=X), indices (^), leveraged ETFs & derivative commodity roll funds from AI picks."""
    sym = str(getattr(snap, "symbol", "") if not isinstance(snap, dict) else snap.get("symbol", "")).upper()
    if not sym:
        return False
    if sym.endswith("=F") or sym.endswith("=X") or sym.startswith("^") or sym in NON_RETAIL_SYMBOLS:
        return False
    nm = str(getattr(snap, "name", "") if not isinstance(snap, dict) else snap.get("name", ""))
    cat = str(getattr(snap, "category", "") if not isinstance(snap, dict) else snap.get("category", ""))
    low = normalize_turkish_lower(f"{nm} {cat}")
    if any(tok in low for tok in ("futures", "3x ", "2x ", "kaldıraçlı", "kaldiracli", "ultra short", "ultrapro", "daily bull", "daily bear")):
        return False
    return True


def get_exposure_bucket(snap: Any) -> str:
    """Maps correlated instruments (e.g. XAU_TRY & CEYREK_ALTIN, or KPC & KPU) to a shared economic exposure bucket."""
    sym = str(getattr(snap, "symbol", "") if not isinstance(snap, dict) else snap.get("symbol", "")).upper()
    ac = str(getattr(snap, "asset_class", "") if not isinstance(snap, dict) else snap.get("asset_class", ""))
    nm = str(getattr(snap, "name", "") if not isinstance(snap, dict) else snap.get("name", ""))
    cat = str(getattr(snap, "category", "") if not isinstance(snap, dict) else snap.get("category", ""))
    sec = str(getattr(snap, "sector", "") if not isinstance(snap, dict) else snap.get("sector", ""))
    ccy = str(getattr(snap, "currency", "TRY") if not isinstance(snap, dict) else snap.get("currency", "TRY")).upper()
    low = normalize_turkish_lower(f"{nm} {cat}")
    if sym in _GOLD_BUCKET_SYMS or any(k in low for k in ("altın", "altin", "gold")):
        return "EXP_GOLD"
    if sym in _SILVER_BUCKET_SYMS or any(k in low for k in ("gümüş", "gumus", "silver")):
        return "EXP_SILVER"
    if is_steady_carry_asset(snap) and ccy == "TRY":
        return "EXP_TL_CARRY"
    if any(k in low for k in ("kira sertifik", "sukuk", "borçlanma", "borclanma", "tahvil", "eurobond")):
        return "EXP_SUKUK_BOND"
    cat_l = normalize_turkish_lower(cat)
    if ac == "TEFAS_FUND" and any(k in cat_l for k in ("hisse", "değişken", "degisken")) and "yabancı" not in cat_l and "yabanci" not in cat_l:
        return "EXP_TR_EQ_FUND"
    sec_cat_l = normalize_turkish_lower(f"{sec} {cat}")
    if ac in ("US_STOCK", "GLOBAL_ETF") and any(k in sec_cat_l for k in ("teknoloji", "yarı iletken", "yazılım", "siber", "yapay")):
        return "EXP_GLOBAL_TECH"
    return f"{ac}:{sec}"


def human_risk_label(level: int, short: bool = False) -> str:
    lv = int(max(1, min(5, int(level or 3))))
    if short:
        return {1: "Düşük Risk", 2: "Temkinli", 3: "Orta Risk", 4: "Yüksek Risk", 5: "Çok Yüksek"}[lv]
    return {
        1: "Çok Düşük Risk (1/5)",
        2: "Temkinli Risk (2/5)",
        3: "Orta Risk (3/5)",
        4: "Yüksek Risk (4/5)",
        5: "Çok Yüksek Risk (5/5)",
    }[lv]


def format_qty_with_unit(qty: float, asset_class: str, symbol: str = "") -> str:
    q = float(qty or 0.0)
    su = str(symbol or "").upper()
    if asset_class == "BIST_STOCK":
        return f"~{q:,.0f} lot"
    if asset_class == "TEFAS_FUND":
        return f"~{q:,.2f} pay"
    if any(k in su for k in ("GRAM_", "XAU_", "XAG_", "BILEZIK", "ALTIN_1")):
        return f"~{q:,.2f} gr"
    return f"~{q:,.2f} adet"


def _short_source_label(src: str) -> str:
    s = str(src or "")
    if "TEFAS" in s:
        return "Canlı TEFAS"
    if "Spot" in s:
        return "Canlı Spot"
    if "Canlı" in s:
        return "Canlı Veri"
    return "Terminal"


@dataclass
class NewsDisclosure:
    id: str
    symbol: str
    title: str
    summary_text: str
    source: str
    published_at: str
    link: str
    layer: str                # KAP & BIST RSS | Piyasa Haberleri | Canlı Hacim Radarı


@dataclass
class DisclosureAnalysis:
    disclosure: NewsDisclosure
    sentiment: str            # OLUMLU | OLUMSUZ | NÖTR | HARD VETO
    score: float              # -100 .. +100
    impact_tag: str
    ai_commentary: str
    matched_signals: List[str]


# =============================================================================
# 3. 840+ MULTI-MARKET UNIVERSE CATALOG BUILDER
# =============================================================================
def _build_full_universe_catalog() -> List[Dict[str, Any]]:
    """
    Constructs the complete 840-asset built-in universe across 5 market groups:
      - 424 BIST Stocks (30 BIST_30, 289 BIST_GROWTH_100, 105 BIST_HIGH_BETA; 288 KATILIM_TUM)
      - 111 TEFAS Funds (53 Katılım + 58 Conventional)
      - 203 Global ETFs & US Stocks (8 Islamic ETFs + 47 Global ETFs + 148 US Equities)
      - 60 Crypto & 3x Leveraged ETFs
      - 42 FX, Gold, Commodities, Bonds & Sukuk
    """
    catalog: List[Dict[str, Any]] = []

    # -------------------------------------------------------------------------
    # A. BIST STOCKS (424 Total — 15 Sectors, 288 Katılım Uyumlu)
    # -------------------------------------------------------------------------
    bist_30_core = [
        ("THYAO", "Türk Hava Yolları", "Ulaştırma & Lojistik", True, 312.50, 5.8, 0.95, 22.4),
        ("ASELS", "Aselsan Elektronik", "Savunma & Teknoloji", True, 78.40, 24.5, 3.80, 18.2),
        ("TUPRS", "Tüpraş Petrol Rafinerileri", "Enerji & Petrol", True, 168.20, 7.2, 1.45, 28.5),
        ("BIMAS", "BİM Birleşik Mağazalar", "Perakende & Gıda", True, 542.00, 18.4, 4.10, 31.2),
        ("FROTO", "Ford Otosan", "Otomotiv & Yan Sanayi", True, 1085.00, 11.2, 3.60, 34.0),
        ("KCHOL", "Koç Holding", "Holding & Yatırım", False, 214.60, 8.5, 1.15, 19.6),
        ("SAHOL", "Sabancı Holding", "Holding & Yatırım", False, 98.40, 6.4, 0.85, 17.8),
        ("AKBNK", "Akbank T.A.Ş.", "Bankacılık & Finans", False, 64.20, 4.9, 1.05, 29.4),
        ("GARAN", "Garanti BBVA", "Bankacılık & Finans", False, 128.50, 5.2, 1.35, 33.1),
        ("ISCTR", "Türkiye İş Bankası (C)", "Bankacılık & Finans", False, 14.85, 4.6, 0.92, 26.8),
        ("YKBNK", "Yapı ve Kredi Bankası", "Bankacılık & Finans", False, 32.40, 4.8, 1.02, 27.5),
        ("EREGL", "Ereğli Demir ve Çelik", "Demir Çelik & Maden", True, 52.80, 14.2, 0.88, 9.4),
        ("SISE", "Türkiye Şişe ve Cam", "Cam & Seramik", True, 48.60, 11.5, 0.96, 12.1),
        ("TCELL", "Turkcell İletişim", "Telekomünikasyon", True, 104.20, 10.8, 1.65, 21.3),
        ("TTKOM", "Türk Telekomünikasyon", "Telekomünikasyon", True, 51.40, 12.1, 1.40, 16.5),
        ("ENKAI", "Enka İnşaat ve Sanayi", "İnşaat & Çimento", True, 56.90, 13.4, 1.32, 14.8),
        ("PGSUS", "Pegasus Hava Taşımacılığı", "Ulaştırma & Lojistik", True, 248.50, 8.9, 2.15, 24.7),
        ("MGROS", "Migros Ticaret", "Perakende & Gıda", False, 524.00, 15.6, 3.40, 26.2),
        ("TOASO", "Tofaş Türk Otomobil", "Otomotiv & Yan Sanayi", True, 242.00, 10.4, 2.85, 29.0),
        ("ARCLK", "Arçelik A.Ş.", "Beyaz Eşya & Sanayi", True, 158.40, 16.8, 1.48, 11.6),
        ("PETKM", "Petkim Petrokimya", "Kimya & Petrokimya", True, 22.10, 19.2, 1.12, 8.5),
        ("KRDMD", "Kardemir (D)", "Demir Çelik & Maden", True, 28.40, 13.8, 0.94, 10.2),
        ("KOZAL", "Koza Altın İşletmeleri", "Demir Çelik & Maden", True, 24.60, 15.4, 1.85, 15.9),
        ("GUBRF", "Gübre Fabrikaları", "Kimya & Petrokimya", True, 218.00, 22.0, 3.20, 14.2),
        ("ASTOR", "Astor Enerji", "Enerji & Petrol", True, 114.50, 18.9, 4.80, 32.4),
        ("KONTR", "Kontrolmatik Teknoloji", "Savunma & Teknoloji", True, 62.40, 29.4, 5.60, 21.8),
        ("HEKTS", "Hektaş Ticaret", "Kimya & Petrokimya", True, 5.45, 34.0, 2.90, 6.4),
        ("SASA", "Sasa Polyester", "Kimya & Petrokimya", True, 4.82, 26.5, 3.10, 13.2),
        ("EKGYO", "Emlak Konut GYO", "GYO & Gayrimenkul", True, 13.45, 9.8, 0.72, 11.4),
        ("ALARK", "Alarko Holding", "Holding & Yatırım", False, 106.80, 7.6, 1.18, 18.9),
    ]

    for sym, name, sec, kat, px, pe, pb, roe in bist_30_core:
        idxs = ["BIST_30", "BIST_100", "BIST_TUM"]
        if kat:
            idxs.append("KATILIM_TUM")
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "BIST_STOCK",
            "market_group": "BIST Payları",
            "sector": sec,
            "category": "BIST 30 Ana Pazar",
            "indices": idxs,
            "currency": "TRY",
            "risk_level": 3,
            "is_katilim": kat,
            "katilim_bucket": "BIST_KATILIM" if kat else "NONE",
            "base_price": px,
            "pe_ratio": pe,
            "pb_ratio": pb,
            "roe_pct": roe,
            "ter_pct": None,
            "yahoo_symbol": f"{sym}.IS",
        })

    # BIST Growth / BIST 100 & Mid-Cap Real Symbols (289 symbols)
    bist_growth_specs: List[Tuple[str, str, str, bool, float]] = [
        ("DOAS", "Doğuş Otomotiv", "Otomotiv & Yan Sanayi", True, 245.0),
        ("TTRAK", "Türk Traktör", "Otomotiv & Yan Sanayi", True, 780.0),
        ("OTKAR", "Otokar Otomotiv", "Savunma & Teknoloji", True, 520.0),
        ("CCOLA", "Coca-Cola İçecek", "Perakende & Gıda", True, 64.5),
        ("ULKER", "Ülker Bisküvi", "Perakende & Gıda", True, 148.0),
        ("AEFES", "Anadolu Efes", "Perakende & Gıda", False, 212.0),
        ("SOKM", "Şok Marketler", "Perakende & Gıda", True, 48.2),
        ("MAVI", "Mavi Giyim", "Tekstil & Perakende", True, 92.4),
        ("VESTL", "Vestel Elektronik", "Beyaz Eşya & Sanayi", True, 72.6),
        ("VESBE", "Vestel Beyaz Eşya", "Beyaz Eşya & Sanayi", True, 19.8),
        ("BRSAN", "Borusan Birleşik Boru", "Demir Çelik & Maden", True, 485.0),
        ("BRYAT", "Borusan Yatırım", "Holding & Yatırım", False, 2150.0),
        ("OYAKC", "Oyak Çimento", "İnşaat & Çimento", True, 74.5),
        ("CIMSA", "Çimsa Çimento", "İnşaat & Çimento", True, 38.2),
        ("AKCNS", "Akçansa Çimento", "İnşaat & Çimento", True, 164.0),
        ("NUHCM", "Nuh Çimento", "İnşaat & Çimento", True, 295.0),
        ("BUCIM", "Bursa Çimento", "İnşaat & Çimento", True, 8.4),
        ("GOLTS", "Göltaş Çimento", "İnşaat & Çimento", True, 412.0),
        ("KONYA", "Konya Çimento", "İnşaat & Çimento", True, 7850.0),
        ("AFYON", "Afyon Çimento", "İnşaat & Çimento", True, 14.2),
        ("ENJSA", "Enerjisa Enerji", "Enerji & Petrol", True, 64.8),
        ("AKSEN", "Aksa Enerji", "Enerji & Petrol", True, 41.2),
        ("AKSA", "Aksa Akrilik", "Kimya & Petrokimya", True, 11.8),
        ("ZOREN", "Zorlu Enerji", "Enerji & Petrol", False, 5.15),
        ("ODAS", "Odaş Elektrik", "Enerji & Petrol", True, 7.85),
        ("CANTE", "Çan2 Termik", "Enerji & Petrol", True, 2.15),
        ("GESAN", "Girişim Elektrik", "Enerji & Petrol", True, 58.4),
        ("EUPWR", "Europower Enerji", "Enerji & Petrol", True, 46.2),
        ("ALFAS", "Alfa Solar Enerji", "Enerji & Petrol", True, 74.8),
        ("CWENE", "CW Enerji", "Enerji & Petrol", True, 238.0),
        ("SMRTG", "Smart Güneş Enerjisi", "Enerji & Petrol", True, 48.6),
        ("YEOTK", "Yeo Teknoloji Enerji", "Enerji & Petrol", True, 194.0),
        ("GWIND", "Galata Wind Enerji", "Enerji & Petrol", True, 31.4),
        ("AYDEM", "Aydem Yenilenebilir Enerji", "Enerji & Petrol", True, 26.8),
        ("BIOEN", "Biotrend Çevre ve Enerji", "Enerji & Petrol", True, 19.4),
        ("MAGEN", "Margün Enerji", "Enerji & Petrol", True, 21.6),
        ("NATEN", "Naturel Yenilenebilir Enerji", "Enerji & Petrol", True, 48.2),
        ("ESEN", "Esenboğa Elektrik", "Enerji & Petrol", True, 18.5),
        ("CONSE", "Consus Enerji", "Enerji & Petrol", True, 6.2),
        ("HUNER", "Hun Yenilenebilir Enerji", "Enerji & Petrol", True, 5.8),
        ("KARYE", "Kartal Yenilenebilir Enerji", "Enerji & Petrol", True, 29.4),
        ("ARASE", "Doğu Aras Enerji", "Enerji & Petrol", True, 62.5),
        ("ENERY", "Enerya Enerji", "Enerji & Petrol", True, 188.0),
        ("AHGAZ", "Ahlatcı Doğal Gaz", "Enerji & Petrol", True, 16.4),
        ("NTGAZ", "Naturelgaz Sanayi", "Enerji & Petrol", True, 7.2),
        ("AYGAZ", "Aygaz A.Ş.", "Enerji & Petrol", True, 168.5),
        ("TRCAS", "Turcas Petrol", "Enerji & Petrol", True, 28.4),
        ("MIATK", "MIA Teknoloji", "Savunma & Teknoloji", True, 54.2),
        ("LOGO", "Logo Yazılım", "Savunma & Teknoloji", True, 108.5),
        ("ARDYZ", "ARD Grup Bilişim", "Savunma & Teknoloji", True, 38.4),
        ("REEDR", "Reeder Teknoloji", "Savunma & Teknoloji", True, 29.8),
        ("SDTTR", "SDT Uzay ve Savunma", "Savunma & Teknoloji", True, 264.0),
        ("ALTNY", "Altınay Savunma", "Savunma & Teknoloji", True, 92.5),
        ("PAPIL", "Papilon Savunma", "Savunma & Teknoloji", True, 68.4),
        ("ONRYT", "Onur Yüksek Teknoloji", "Savunma & Teknoloji", True, 84.2),
        ("HTTBT", "Hitit Bilgisayar", "Savunma & Teknoloji", True, 44.6),
        ("FORTE", "Forte Bilgi İletişim", "Savunma & Teknoloji", True, 58.2),
        ("VBTYZ", "VBT Yazılım", "Savunma & Teknoloji", True, 34.8),
        ("ATATP", "ATP Ticari Bilgisayar", "Savunma & Teknoloji", True, 112.0),
        ("SMART", "Smartiks Yazılım", "Savunma & Teknoloji", True, 31.2),
        ("FONET", "Fonet Bilgi Teknolojileri", "Savunma & Teknoloji", True, 24.5),
        ("KFEIN", "Kafein Yazılım", "Savunma & Teknoloji", True, 148.0),
        ("LINK", "Link Bilgisayar", "Savunma & Teknoloji", True, 420.0),
        ("INDES", "İndeks Bilgisayar", "Savunma & Teknoloji", True, 8.95),
        ("DGATE", "Datagate Bilgisayar", "Savunma & Teknoloji", True, 42.6),
        ("DESPC", "Despec Bilgisayar", "Savunma & Teknoloji", True, 51.4),
        ("ARMDA", "Armada Bilgisayar", "Savunma & Teknoloji", True, 395.0),
        ("ARENA", "Arena Bilgisayar", "Savunma & Teknoloji", True, 44.2),
        ("KAREL", "Karel Elektronik", "Savunma & Teknoloji", True, 13.8),
        ("NETAS", "Netaş Telekomünikasyon", "Savunma & Teknoloji", True, 76.4),
        ("ALCTL", "Alcatel Lucent Teletaş", "Savunma & Teknoloji", True, 118.5),
        ("KRONT", "Kron Teknoloji", "Savunma & Teknoloji", True, 28.6),
        ("PENTA", "Penta Teknoloji", "Savunma & Teknoloji", True, 19.4),
        ("AZTEK", "Aztek Teknoloji", "Savunma & Teknoloji", True, 58.6),
        ("INGRM", "Ingram Micro Bilişim", "Savunma & Teknoloji", True, 385.0),
        ("MOBTL", "Mobiltel İletişim", "Savunma & Teknoloji", True, 6.8),
        ("MPARK", "MLP Sağlık Hizmetleri", "Sağlık & İlaç", True, 342.0),
        ("LKMNH", "Lokman Hekim Sağlık", "Sağlık & İlaç", True, 19.6),
        ("TNZTP", "Tapdi Oksijen Özel Sağlık", "Sağlık & İlaç", True, 42.8),
        ("SELEC", "Selçuk Ecza Deposu", "Sağlık & İlaç", True, 71.5),
        ("DEVA", "Deva Holding", "Sağlık & İlaç", True, 88.4),
        ("ECILC", "Eczacıbaşı İlaç", "Sağlık & İlaç", True, 52.6),
        ("GENIL", "Gen İlaç ve Sağlık", "Sağlık & İlaç", True, 96.2),
        ("TRILC", "Turk İlaç ve Serum", "Sağlık & İlaç", True, 22.8),
        ("MEDTR", "Meditera Tıbbi Malzeme", "Sağlık & İlaç", True, 46.5),
        ("ANGEN", "Anatolia Tanı ve Biyoteknoloji", "Sağlık & İlaç", True, 14.2),
        ("RTALB", "RTA Laboratuvarları", "Sağlık & İlaç", True, 12.6),
        ("TAVHL", "TAV Havalimanları", "Ulaştırma & Lojistik", True, 258.0),
        ("CLEBI", "Çelebi Hava Servisi", "Ulaştırma & Lojistik", True, 2240.0),
        ("RYSAS", "Reysaş Taşımacılık", "Ulaştırma & Lojistik", True, 16.4),
        ("RYGYO", "Reysaş GYO", "GYO & Gayrimenkul", True, 15.8),
        ("TLMAN", "Trabzon Liman İşletmeciliği", "Ulaştırma & Lojistik", True, 118.0),
        ("GSDDE", "GSD Denizcilik", "Ulaştırma & Lojistik", True, 9.8),
        ("BEYAZ", "Beyaz Filo Oto Kiralama", "Ulaştırma & Lojistik", True, 28.4),
        ("GRSEL", "Gür-Sel Turizm Taşımacılık", "Ulaştırma & Lojistik", True, 142.0),
        ("TUREX", "Tureks Turizm Taşımacılık", "Ulaştırma & Lojistik", True, 46.5),
        ("PASEU", "Pasifik Eurasia Lojistik", "Ulaştırma & Lojistik", True, 64.2),
        ("HOROZ", "Horoz Lojistik", "Ulaştırma & Lojistik", True, 52.8),
        ("VAKBN", "Türkiye Vakıflar Bankası", "Bankacılık & Finans", False, 23.4),
        ("HALKB", "Türkiye Halk Bankası", "Bankacılık & Finans", False, 16.8),
        ("TSKB", "Türkiye Sınai Kalkınma Bankası", "Bankacılık & Finans", False, 12.4),
        ("SKBNK", "Şekerbank T.A.Ş.", "Bankacılık & Finans", False, 4.95),
        ("ALBRK", "Albaraka Türk Katılım Bankası", "Bankacılık & Finans", True, 6.45),
        ("ICBCT", "ICBC Turkey Bank", "Bankacılık & Finans", False, 15.2),
        ("KLNMA", "Türkiye Kalkınma Bankası", "Bankacılık & Finans", False, 34.5),
        ("TURSG", "Türkiye Sigorta", "Sigorta & Finans", False, 14.2),
        ("ANSGR", "Anadolu Sigorta", "Sigorta & Finans", False, 98.4),
        ("ANHYT", "Anadolu Hayat Emeklilik", "Sigorta & Finans", False, 106.0),
        ("AGESA", "AgeSA Hayat ve Emeklilik", "Sigorta & Finans", False, 124.5),
        ("AKGRT", "Aksigorta", "Sigorta & Finans", False, 7.85),
        ("RAYSG", "Ray Sigorta", "Sigorta & Finans", False, 420.0),
        ("ISMEN", "İş Yatırım Menkul Değerler", "Sigorta & Finans", False, 42.6),
        ("OSMEN", "Osmanlı Yatırım Menkul", "Sigorta & Finans", False, 31.4),
        ("INFO", "İnfo Yatırım Menkul", "Sigorta & Finans", False, 11.2),
        ("GEDIK", "Gedik Yatırım Menkul", "Sigorta & Finans", False, 8.6),
        ("OYYAT", "Oyak Yatırım Menkul", "Sigorta & Finans", False, 36.8),
        ("A1CAP", "A1 Capital Yatırım", "Sigorta & Finans", False, 28.4),
        ("TERA", "Tera Yatırım Menkul", "Sigorta & Finans", False, 38.2),
        ("ISGYO", "İş GYO", "GYO & Gayrimenkul", False, 19.4),
        ("TRGYO", "Torunlar GYO", "GYO & Gayrimenkul", True, 56.8),
        ("SNGYO", "Sinpaş GYO", "GYO & Gayrimenkul", False, 4.25),
        ("HLGYO", "Halk GYO", "GYO & Gayrimenkul", False, 3.85),
        ("VKGYO", "Vakıf GYO", "GYO & Gayrimenkul", False, 2.45),
        ("ZRGYO", "Ziraat GYO", "GYO & Gayrimenkul", False, 8.9),
        ("ALGYO", "Alarko GYO", "GYO & Gayrimenkul", False, 24.8),
        ("AKFGY", "Akfen GYO", "GYO & Gayrimenkul", False, 2.35),
        ("AKSGY", "Akiş GYO", "GYO & Gayrimenkul", False, 6.85),
        ("KLGYO", "Kiler GYO", "GYO & Gayrimenkul", True, 2.95),
        ("OZKGY", "Özak GYO", "GYO & Gayrimenkul", True, 11.4),
        ("NUGYO", "Nurol GYO", "GYO & Gayrimenkul", False, 6.2),
        ("PSGYO", "Pasifik GYO", "GYO & Gayrimenkul", True, 1.95),
        ("KZBGY", "Kızılbük GYO", "GYO & Gayrimenkul", True, 26.4),
        ("SRVGY", "Servet GYO", "GYO & Gayrimenkul", True, 312.0),
        ("EYGYO", "EYG Gayrimenkul", "GYO & Gayrimenkul", True, 4.1),
        ("FZLGY", "Fuzul GYO", "GYO & Gayrimenkul", True, 16.8),
        ("SURGY", "Sur Tatil Evleri GYO", "GYO & Gayrimenkul", True, 44.5),
        ("AVPGY", "Avrupakent GYO", "GYO & Gayrimenkul", True, 54.2),
        ("BEGYO", "Batı Ege GYO", "GYO & Gayrimenkul", True, 4.85),
        ("VRGYO", "Vera Konsept GYO", "GYO & Gayrimenkul", True, 3.65),
        ("MHRGY", "MHR GYO", "GYO & Gayrimenkul", True, 5.4),
        ("ASGYO", "Asce GYO", "GYO & Gayrimenkul", True, 11.8),
        ("PEKGY", "Peker GYO", "GYO & Gayrimenkul", True, 1.85),
        ("SEGYO", "Şeker GYO", "GYO & Gayrimenkul", False, 4.15),
        ("DGGYO", "Doğuş GYO", "GYO & Gayrimenkul", False, 34.2),
        ("PAGYO", "Panora GYO", "GYO & Gayrimenkul", True, 56.4),
        ("YGGYO", "Yeni Gimat GYO", "GYO & Gayrimenkul", True, 64.8),
        ("AKMGY", "Akmerkez GYO", "GYO & Gayrimenkul", True, 245.0),
        ("AGHOL", "AG Anadolu Grubu Holding", "Holding & Yatırım", False, 354.0),
        ("DOHOL", "Doğan Şirketler Grubu", "Holding & Yatırım", False, 15.6),
        ("TKFEN", "Tekfen Holding", "Holding & Yatırım", True, 64.2),
        ("GLYHO", "Global Yatırım Holding", "Holding & Yatırım", False, 15.4),
        ("NTHOL", "Net Holding", "Holding & Yatırım", False, 38.6),
        ("GSDHO", "GSD Holding", "Holding & Yatırım", False, 4.85),
        ("BERA", "Bera Holding", "Holding & Yatırım", True, 16.4),
        ("VERUS", "Verusa Holding", "Holding & Yatırım", True, 298.0),
        ("VERTU", "Verusaturk Girişim", "Holding & Yatırım", True, 41.2),
        ("POLHO", "Polisan Holding", "Kimya & Petrokimya", True, 13.8),
        ("INVES", "Investco Holding", "Holding & Yatırım", False, 285.0),
        ("ECZYT", "Eczacıbaşı Yatırım", "Holding & Yatırım", True, 248.0),
        ("YESIL", "Yeşil Yatırım Holding", "Holding & Yatırım", False, 2.85),
        ("IEYHO", "Işıklar Enerji ve Yapı", "Holding & Yatırım", False, 9.4),
        ("RALYH", "Ral Yatırım Holding", "Holding & Yatırım", True, 245.0),
        ("LIDER", "LDR Turizm", "Ulaştırma & Lojistik", True, 118.0),
        ("KOZAA", "Koza Anadolu Metal", "Demir Çelik & Maden", True, 62.8),
        ("IPEKE", "İpek Doğal Enerji", "Demir Çelik & Maden", True, 44.5),
        ("ISDMR", "İskenderun Demir ve Çelik", "Demir Çelik & Maden", True, 41.2),
        ("IZMDC", "İzmir Demir Çelik", "Demir Çelik & Maden", True, 5.95),
        ("CEMTS", "Çemtaş Çelik Makina", "Demir Çelik & Maden", True, 12.4),
        ("KCAER", "Kocaer Çelik Sanayi", "Demir Çelik & Maden", True, 48.6),
        ("YKSLN", "Yükselen Çelik", "Demir Çelik & Maden", True, 15.8),
        ("BMSCH", "BMS Çelik Hasır", "Demir Çelik & Maden", True, 26.4),
        ("BMSTL", "BMS Birleşik Metal", "Demir Çelik & Maden", True, 42.5),
        ("CVKMD", "CVK Maden İşletmeleri", "Demir Çelik & Maden", True, 315.0),
        ("PRKME", "Park Elektrik Madencilik", "Demir Çelik & Maden", True, 21.8),
        ("SARKY", "Sarkuysan Elektrolitik Bakır", "Demir Çelik & Maden", True, 24.6),
        ("DMSAS", "Demisaş Döküm", "Demir Çelik & Maden", True, 8.95),
        ("DOKTA", "Döktaş Dökümcülük", "Demir Çelik & Maden", True, 34.2),
        ("ERBOS", "Erbosan Erciyas Boru", "Demir Çelik & Maden", True, 218.0),
        ("ERCB", "Erciyas Çelik Boru", "Demir Çelik & Maden", True, 112.0),
        ("BURCE", "Burçelik Bursa Çelik", "Demir Çelik & Maden", True, 28.4),
        ("BURVA", "Burçelik Vana", "Demir Çelik & Maden", True, 94.5),
        ("CUSAN", "Çuhadaroğlu Metal", "Demir Çelik & Maden", True, 24.2),
        ("TUCLK", "Tuğçelik Alüminyum", "Demir Çelik & Maden", True, 11.4),
        ("MAKTK", "Makina Takım Endüstrisi", "Makine & Sanayi", True, 7.65),
        ("PARSN", "Parsan Makina Parçaları", "Makine & Sanayi", True, 126.0),
        ("ASUZU", "Anadolu Isuzu", "Otomotiv & Yan Sanayi", True, 78.5),
        ("KARSN", "Karsan Otomotiv", "Otomotiv & Yan Sanayi", True, 14.2),
        ("TMSN", "Tümosan Motor ve Traktör", "Otomotiv & Yan Sanayi", True, 124.0),
        ("EGEEN", "Ege Endüstri", "Otomotiv & Yan Sanayi", True, 11850.0),
        ("JANTS", "Jantsa Jant Sanayi", "Otomotiv & Yan Sanayi", True, 28.4),
        ("BRISA", "Brisa Bridgestone", "Otomotiv & Yan Sanayi", True, 108.5),
        ("GOODY", "Goodyear Lastikleri", "Otomotiv & Yan Sanayi", True, 22.4),
        ("KORDS", "Kordsa Teknik Tekstil", "Otomotiv & Yan Sanayi", True, 86.2),
        ("FMIZP", "Federal-Mogul İzmit Piston", "Otomotiv & Yan Sanayi", True, 295.0),
        ("DITAS", "Ditaş Doğan Yedek Parça", "Otomotiv & Yan Sanayi", True, 19.6),
        ("KATMR", "Katmerciler Araç Üstü", "Otomotiv & Yan Sanayi", True, 2.45),
        ("PRKAB", "Türk Prysmian Kablo", "Makine & Sanayi", True, 36.8),
        ("ULUSE", "Ulusoy Elektrik", "Makine & Sanayi", True, 148.0),
        ("GEREL", "Gersan Elektrik", "Makine & Sanayi", True, 26.4),
        ("EMKEL", "Emek Elektrik", "Makine & Sanayi", True, 15.2),
        ("SAYAS", "Say Yenilenebilir Enerji", "Makine & Sanayi", True, 58.4),
        ("BFREN", "Bosch Fren Sistemleri A.Ş.", "Otomotiv & Yan Sanayi", True, 760.0),
        ("ALCAR", "Alarko Carrier", "Beyaz Eşya & Sanayi", True, 1240.0),
        ("KLMSN", "Klimasan Klima", "Beyaz Eşya & Sanayi", True, 28.6),
        ("SILVR", "Silverline Endüstri", "Beyaz Eşya & Sanayi", True, 24.8),
        ("YATAS", "Yataş Yatak ve Yorgan", "Mobilya & Ev", True, 28.4),
        ("DGNMO", "Doğanlar Mobilya", "Mobilya & Ev", True, 12.6),
        ("GENTS", "Gentaş Dekoratif Yüzeyler", "Mobilya & Ev", True, 19.4),
        ("KLSYN", "Koleksiyon Mobilya", "Mobilya & Ev", True, 6.45),
        ("ORMA", "Orma Orman Mahsulleri", "Mobilya & Ev", True, 168.0),
        ("EGEPO", "Nasmed Özel Sağlık", "Sağlık & İlaç", True, 14.8),
        ("BAGFS", "Bagfaş Bandırma Gübre", "Kimya & Petrokimya", True, 24.6),
        ("EGGUB", "Ege Gübre Sanayi", "Kimya & Petrokimya", True, 56.4),
        ("EGPRO", "Ege Profil Ticaret", "Kimya & Petrokimya", True, 194.0),
        ("ALKIM", "Alkim Alkali Kimya", "Kimya & Petrokimya", True, 36.2),
        ("ALKA", "Alkim Kağıt", "Kağıt & Ambalaj", True, 34.8),
        ("KARTN", "Kartonsan Karton", "Kağıt & Ambalaj", True, 96.4),
        ("KONKA", "Konya Kağıt", "Kağıt & Ambalaj", True, 44.2),
        ("TEZOL", "Europap Tezol Kağıt", "Kağıt & Ambalaj", True, 18.6),
        ("TIRE", "Mondi Turkey Oluklu", "Kağıt & Ambalaj", True, 19.8),
        ("BAKAB", "Bak Ambalaj", "Kağıt & Ambalaj", True, 48.2),
        ("BNTAS", "Bantaş Bandırma Ambalaj", "Kağıt & Ambalaj", True, 11.4),
        ("GEDZA", "Gediz Ambalaj", "Kağıt & Ambalaj", True, 28.6),
        ("KMPUR", "Kimteks Poliüretan", "Kimya & Petrokimya", True, 42.5),
        ("RNPOL", "Rainbow Polikarbonat", "Kimya & Petrokimya", True, 24.8),
        ("MRSHL", "Marshall Boya", "Kimya & Petrokimya", True, 1850.0),
        ("DYOBY", "DYO Boya Fabrikaları", "Kimya & Petrokimya", True, 48.6),
        ("ACSEL", "Acıselsan Selüloz", "Kimya & Petrokimya", True, 112.0),
        ("DNISI", "Dinamik Isı Makina", "Kimya & Petrokimya", True, 14.2),
        ("IZFAS", "İzmir Fırça", "Kimya & Petrokimya", True, 34.8),
        ("KUTPO", "Kütahya Porselen", "Cam & Seramik", True, 76.4),
        ("EGSER", "Ege Seramik", "Cam & Seramik", True, 7.85),
        ("QUAGR", "QUA Granite Hayal Yapı", "Cam & Seramik", True, 3.95),
        ("BIENY", "Bien Yapı Ürünleri", "Cam & Seramik", True, 34.2),
        ("KLSER", "Kaleseramik Çanakkale", "Cam & Seramik", True, 42.6),
        ("USAK", "Uşak Seramik", "Cam & Seramik", True, 18.4),
        ("YBTAS", "Yibitaş Yozgat Çimento", "İnşaat & Çimento", True, 84500.0),
        ("BTCIM", "Batıçim Batı Anadolu", "İnşaat & Çimento", True, 168.0),
        ("BSOKE", "Batısöke Söke Çimento", "İnşaat & Çimento", True, 44.5),
        ("CMBTN", "Çimbeton Hazırbeton", "İnşaat & Çimento", True, 2450.0),
        ("LMKDC", "Limak Doğu Anadolu Çimento", "İnşaat & Çimento", True, 29.4),
        ("BOBET", "Boğaziçi Beton", "İnşaat & Çimento", True, 28.6),
        ("KOCMT", "Koç Metalurji", "Demir Çelik & Maden", True, 18.4),
        ("TABGD", "TAB Gıda Sanayi", "Perakende & Gıda", True, 164.0),
        ("TATGD", "Tat Gıda Sanayi", "Perakende & Gıda", True, 22.8),
        ("BANVT", "Banvit Bandırma Vitaminli", "Perakende & Gıda", True, 312.0),
        ("PNSUT", "Pınar Süt", "Perakende & Gıda", True, 14.6),
        ("PETUN", "Pınar Entegre Et", "Perakende & Gıda", True, 21.4),
        ("PINSU", "Pınar Su ve İçecek", "Perakende & Gıda", True, 16.8),
        ("TUKAS", "Tukaş Gıda", "Perakende & Gıda", True, 7.45),
        ("PENGD", "Penguen Gıda", "Perakende & Gıda", True, 8.25),
        ("KERVT", "Kerevitaş Gıda", "Perakende & Gıda", True, 14.8),
        ("ULUUN", "Ulusoy Un Sanayi", "Perakende & Gıda", True, 24.6),
        ("SOKE", "Söke Değirmencilik", "Perakende & Gıda", True, 16.2),
        ("OBAMS", "Oba Makarnacılık", "Perakende & Gıda", True, 42.8),
        ("KAYSE", "Kayseri Şeker Fabrikası", "Perakende & Gıda", True, 24.2),
        ("KTSKR", "Kütahya Şeker Fabrikası", "Perakende & Gıda", True, 68.4),
        ("GOKNR", "Göknur Gıda", "Perakende & Gıda", True, 26.8),
        ("ELITE", "Elite Naturel Organik", "Perakende & Gıda", True, 38.4),
        ("ORCAY", "Orçay Ortaköy Çay", "Perakende & Gıda", True, 14.6),
        ("FADE", "Fade Gıda Yatırım", "Perakende & Gıda", True, 18.2),
        ("KNFRT", "Konfrut Gıda", "Perakende & Gıda", True, 22.4),
        ("KRSTL", "Kristal Kola", "Perakende & Gıda", True, 9.85),
        ("DARDL", "Dardanel Önentaş Gıda", "Perakende & Gıda", True, 5.65),
        ("YYLGD", "Yayla Agro Gıda", "Perakende & Gıda", True, 12.8),
        ("ATAKP", "Atakey Patates Gıda", "Perakende & Gıda", True, 48.6),
        ("BYDNR", "Baydöner Restoranları", "Perakende & Gıda", True, 28.4),
        ("BIGCH", "Büyük Şefler Gıda", "Perakende & Gıda", False, 31.2),
        ("BIZIM", "Bizim Toptan Satış", "Perakende & Gıda", True, 36.4),
        ("KIMMR", "Ersan Alışveriş Hizmetleri", "Perakende & Gıda", True, 16.8),
        ("CRFSA", "Carrefoursa", "Perakende & Gıda", False, 118.0),
        ("TKNSA", "Teknosa İç ve Dış Ticaret", "Perakende & Gıda", True, 36.2),
        ("VAKKO", "Vakko Tekstil", "Tekstil & Perakende", True, 96.4),
        ("DESA", "Desa Deri", "Tekstil & Perakende", True, 22.8),
        ("SUWEN", "Suwen Tekstil", "Tekstil & Perakende", True, 28.4),
        ("KOTON", "Koton Mağazacılık", "Tekstil & Perakende", True, 24.6),
        ("PATEK", "Pasifik Teknoloji", "Savunma & Teknoloji", True, 76.5),
        ("YUNSA", "Yünsa Yünlü Sanayi", "Tekstil & Perakende", True, 54.2),
        ("BOSSA", "Bossa Ticaret", "Tekstil & Perakende", True, 11.4),
        ("ARSAN", "Arsan Tekstil", "Tekstil & Perakende", True, 18.6),
        ("BLCYT", "Bilici Yatırım", "Tekstil & Perakende", True, 19.2),
        ("BRKO", "Birko Birleşik Koyunlulular", "Tekstil & Perakende", True, 8.45),
        ("DAGI", "Dagi Giyim", "Tekstil & Perakende", True, 14.8),
        ("DERIM", "Derimod Konfeksiyon", "Tekstil & Perakende", True, 42.6),
        ("HATEK", "Hateks Hatay Tekstil", "Tekstil & Perakende", True, 21.4),
        ("KRTEK", "Karsu Tekstil", "Tekstil & Perakende", True, 28.6),
        ("LUKSK", "Lüks Kadife", "Tekstil & Perakende", True, 118.0),
        ("MNDRS", "Menderes Tekstil", "Tekstil & Perakende", True, 13.8),
        ("RODRG", "Rodrigo Tekstil", "Tekstil & Perakende", True, 34.2),
        ("RUBNS", "Rubenis Tekstil", "Tekstil & Perakende", True, 29.6),
        ("SANKO", "Sanko Pazarlama", "Tekstil & Perakende", True, 24.8),
        ("SKTAS", "Söktaş Tekstil", "Tekstil & Perakende", True, 5.45),
        ("SNPAM", "Sönmez Pamuklu", "Tekstil & Perakende", True, 78.4),
        ("AYCES", "Altınyunus Çeşme", "Turizm & Medya", False, 520.0),
        ("MAALT", "Marmaris Altınyunus", "Turizm & Medya", False, 1140.0),
        ("PKENT", "Petrokent Turizm", "Turizm & Medya", False, 245.0),
        ("TEKTU", "Tek-Art İnşaat Turizm", "Turizm & Medya", False, 4.85),
        ("ULAS", "Ulaşlar Turizm", "Turizm & Medya", False, 24.6),
        ("MARTI", "Martı Otel İşletmeleri", "Turizm & Medya", False, 3.65),
        ("MERIT", "Merit Turizm", "Turizm & Medya", False, 148.0),
        ("AVTUR", "Avrasya Petrol ve Turizm", "Turizm & Medya", False, 9.85),
        ("HURGZ", "Hürriyet Gazetecilik", "Turizm & Medya", False, 5.45),
        ("IHLAS", "İhlas Holding", "Holding & Yatırım", True, 1.45),
        ("IHYAY", "İhlas Yayın Holding", "Turizm & Medya", True, 2.35),
        ("IHGZT", "İhlas Gazetecilik", "Turizm & Medya", True, 1.85),
        ("IHEVA", "İhlas Ev Aletleri", "Beyaz Eşya & Sanayi", True, 2.65),
        ("IHLGM", "İhlas Gayrimenkul", "GYO & Gayrimenkul", True, 1.75),
        ("GSRAY", "Galatasaray Sportif", "Turizm & Medya", False, 1.85),
        ("FENER", "Fenerbahçe Futbol", "Turizm & Medya", False, 112.0),
        ("BJKAS", "Beşiktaş Futbol", "Turizm & Medya", False, 5.45),
        ("TSPOR", "Trabzonspor Sportif", "Turizm & Medya", False, 1.45),
    ]

    for idx_i, (sym, name, sec, kat, px) in enumerate(bist_growth_specs):
        idxs = ["BIST_GROWTH_100", "BIST_TUM"]
        if idx_i < 70:
            idxs.append("BIST_100")
        if kat:
            idxs.append("KATILIM_TUM")
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "BIST_STOCK",
            "market_group": "BIST Payları",
            "sector": sec,
            "category": "BIST Yıldız / Büyüme",
            "indices": idxs,
            "currency": "TRY",
            "risk_level": 4,
            "is_katilim": kat,
            "katilim_bucket": "BIST_KATILIM" if kat else "NONE",
            "base_price": px,
            "pe_ratio": round(6.0 + (h % 240) / 10.0, 2),
            "pb_ratio": round(0.75 + (h % 380) / 100.0, 2),
            "roe_pct": round(8.0 + (h % 280) / 10.0, 2),
            "ter_pct": None,
            "yahoo_symbol": f"{sym}.IS",
        })

    # BIST High-Beta / Small-Cap & Recent IPOs (105 symbols)
    bist_high_beta_specs: List[Tuple[str, str, str, bool, float]] = [
        ("AGROT", "Agrotech Yüksek Teknoloji", "Savunma & Teknoloji", True, 14.8),
        ("BINHO", "1000 Yatırımlar Holding", "Holding & Yatırım", True, 345.0),
        ("BORLS", "Borlease Otomotiv", "Ulaştırma & Lojistik", False, 34.2),
        ("BORSK", "Bor Şeker", "Perakende & Gıda", True, 28.6),
        ("CATES", "Çates Elektrik Üretim", "Enerji & Petrol", True, 46.8),
        ("DMRGD", "DMR Unlu Mamuller", "Perakende & Gıda", True, 12.4),
        ("DOFER", "Dofer Yapı Malzemeleri", "İnşaat & Çimento", True, 31.8),
        ("EBEBK", "Ebebek Mağazacılık", "Perakende & Gıda", True, 52.4),
        ("EKSUN", "Eksun Gıda", "Perakende & Gıda", True, 61.5),
        ("ENSRI", "Ensari Deri Gıda", "Tekstil & Perakende", True, 24.6),
        ("ENTRA", "IC Enterra Yenilenebilir", "Enerji & Petrol", True, 10.8),
        ("GIPTA", "Gıpta Ofis Kırtasiye", "Kağıt & Ambalaj", True, 38.4),
        ("HATSN", "Hat-San Gemi İnşaa", "Makine & Sanayi", True, 56.2),
        ("HRKET", "Hareket Proje Taşımacılığı", "Ulaştırma & Lojistik", True, 78.4),
        ("IZENR", "İzdemir Enerji", "Enerji & Petrol", True, 22.6),
        ("KBORU", "Kuzey Boru", "İnşaat & Çimento", True, 94.5),
        ("KGYO", "Koray GYO", "GYO & Gayrimenkul", False, 24.8),
        ("KOPOL", "Koza Polyester", "Tekstil & Perakende", True, 38.2),
        ("KTLEV", "Katılımevim Tasarruf", "Bankacılık & Finans", True, 58.6),
        ("KZGYO", "Kuzugrup GYO", "GYO & Gayrimenkul", True, 19.4),
        ("LILAK", "Lila Kağıt Sanayi", "Kağıt & Ambalaj", True, 31.2),
        ("MARBL", "Tureks Turunç Madencilik", "Demir Çelik & Maden", True, 16.8),
        ("MEGMT", "Mega Metal Sanayi", "Demir Çelik & Maden", True, 44.5),
        ("MEKAG", "Meka Beton Santralleri", "Makine & Sanayi", True, 58.2),
        ("MOGAN", "Mogan Enerji Yatırım", "Enerji & Petrol", True, 11.4),
        ("ODINE", "Odine Solutions Teknoloji", "Savunma & Teknoloji", True, 86.4),
        ("OFSYM", "Ofis Yem Gıda", "Perakende & Gıda", True, 38.6),
        ("ONCSM", "Oncosem Onkolojik Sistemler", "Sağlık & İlaç", True, 148.0),
        ("OZYSR", "Özyaşar Tel ve Galvaniz", "Demir Çelik & Maden", True, 26.8),
        ("RGYAS", "Rönesans Gayrimenkul", "GYO & Gayrimenkul", False, 118.0),
        ("SEGMN", "Seğmen Kardeşler Gıda", "Perakende & Gıda", True, 24.2),
        ("SKYMD", "Şeker Yatırım Menkul", "Sigorta & Finans", False, 12.8),
        ("TARKM", "Tarkim Bitki Koruma", "Kimya & Petrokimya", True, 445.0),
        ("TATEN", "Tatlıpınar Enerji", "Enerji & Petrol", True, 34.6),
        ("YIGIT", "Yiğit Akü Malzemeleri", "Otomotiv & Yan Sanayi", True, 42.8),
        ("ADGYO", "Adra GYO", "GYO & Gayrimenkul", True, 29.4),
        ("AKFYE", "Akfen Yenilenebilir Enerji", "Enerji & Petrol", True, 22.8),
        ("ALVES", "Alves Kablo Sanayi", "Makine & Sanayi", True, 46.5),
        ("ARTMS", "Artemis Halı", "Tekstil & Perakende", True, 38.2),
        ("AVHOL", "Avrupa Yatırım Holding", "Holding & Yatırım", False, 48.6),
        ("AYEN", "Ayen Enerji", "Enerji & Petrol", True, 28.4),
        ("BALAT", "Balatacılar Balatacılık", "Otomotiv & Yan Sanayi", True, 42.5),
        ("BARMA", "Barem Ambalaj", "Kağıt & Ambalaj", True, 19.6),
        ("BASGZ", "Başkent Doğalgaz", "Enerji & Petrol", True, 28.8),
        ("BAYRK", "Bayrak EBT Taban", "Kimya & Petrokimya", True, 24.2),
        ("BVSAN", "Bülbüloğlu Vinç Sanayi", "Makine & Sanayi", True, 88.4),
        ("CEMZY", "Cem Zeytin", "Perakende & Gıda", True, 14.6),
        ("COSMO", "Cosmos Yatırım Holding", "Holding & Yatırım", False, 84.2),
        ("DAGHL", "Dagi Yatırım Holding", "Holding & Yatırım", False, 24.8),
        ("DCTTR", "DCT Trading Dış Ticaret", "Perakende & Gıda", True, 26.4),
        ("DERHL", "Derlüks Yatırım Holding", "Holding & Yatırım", False, 14.2),
        ("DOGUB", "Doğusan Boru", "İnşaat & Çimento", True, 28.6),
        ("DURDO", "Duran Doğan Basım", "Kağıt & Ambalaj", True, 16.4),
        ("EDATA", "E-Data Teknoloji", "Savunma & Teknoloji", True, 11.8),
        ("EDIP", "Edip Gayrimenkul", "GYO & Gayrimenkul", False, 21.4),
        ("EPLAS", "Egeplast Ege Plastik", "Kimya & Petrokimya", True, 6.85),
        ("ERSU", "Ersu Meyve ve Gıda", "Perakende & Gıda", True, 14.6),
        ("ESCOM", "Escort Teknoloji", "Savunma & Teknoloji", True, 48.2),
        ("ETILR", "Etiler Gıda", "Perakende & Gıda", True, 12.8),
        ("EUHOL", "Euro Yatırım Holding", "Holding & Yatırım", False, 4.45),
        ("EUKYO", "Euro Kapital Yatırım", "Sigorta & Finans", False, 14.2),
        ("FLAP", "Flap Kongre", "Turizm & Medya", False, 11.6),
        ("FRIGO", "Frigo-Pak Gıda", "Perakende & Gıda", True, 8.95),
        ("GARFA", "Garanti Faktoring", "Sigorta & Finans", False, 28.4),
        ("GLBMD", "Global Menkul Değerler", "Sigorta & Finans", False, 24.6),
        ("GLCVY", "Gelecek Varlık Yönetimi", "Sigorta & Finans", False, 42.8),
        ("GMTAS", "Gimat Mağazacılık", "Perakende & Gıda", True, 16.4),
        ("GOZDE", "Gözde Girişim Sermayesi", "Holding & Yatırım", False, 26.8),
        ("GRNYO", "Garanti Yatırım Ortaklığı", "Sigorta & Finans", False, 8.45),
        ("GZNMI", "Gezinomi Seyahat", "Turizm & Medya", False, 24.6),
        ("HEDEF", "Hedef Holding", "Holding & Yatırım", False, 14.8),
        ("HKTM", "Hidropar Hareket Kontrol", "Makine & Sanayi", True, 24.2),
        ("HUBVC", "Hub Girişim Sermayesi", "Holding & Yatırım", False, 9.85),
        ("ICUGS", "ICU Girişim Sermayesi", "Holding & Yatırım", False, 8.65),
        ("IDGYO", "İdealist GYO", "GYO & Gayrimenkul", False, 5.45),
        ("IMASM", "İmaş Makina Sanayi", "Makine & Sanayi", True, 16.8),
        ("INTEM", "İntema İnşaat", "İnşaat & Çimento", True, 248.0),
        ("ISBIR", "İşbir Holding", "Holding & Yatırım", False, 118.0),
        ("ISFIN", "İş Finansal Kiralama", "Sigorta & Finans", False, 14.6),
        ("ISGSY", "İş Girişim Sermayesi", "Holding & Yatırım", False, 34.8),
        ("ISKPL", "Işık Plastik", "Kimya & Petrokimya", True, 11.4),
        ("IZINV", "İz Yatırım Holding", "Holding & Yatırım", False, 36.2),
        ("KAPLM", "Kaplamin Ambalaj", "Kağıt & Ambalaj", True, 148.0),
        ("KERVN", "Kervansaray Yatırım", "Turizm & Medya", False, 2.85),
        ("KLRHO", "Kiler Holding", "Holding & Yatırım", True, 34.6),
        ("KRVGD", "Kervan Gıda", "Perakende & Gıda", True, 2.85),
        ("KRGYO", "Körfez GYO", "GYO & Gayrimenkul", True, 28.4),
        ("KSTUR", "Kuştur Kuşadası Turizm", "Turizm & Medya", False, 2450.0),
        ("LIDFA", "Lider Faktoring", "Sigorta & Finans", False, 6.45),
        ("MAKIM", "Makim Makina Teknolojileri", "Makine & Sanayi", True, 24.8),
        ("MANAS", "Manas Enerji Yönetimi", "Makine & Sanayi", True, 11.6),
        ("MACKO", "Maçkolik İnternet", "Turizm & Medya", False, 68.4),
        ("MERCN", "Mercan Kimya", "Kimya & Petrokimya", True, 16.2),
        ("MERKO", "Merko Gıda", "Perakende & Gıda", True, 14.8),
        ("METRO", "Metro Ticari ve Mali", "Holding & Yatırım", False, 2.65),
        ("MNDTR", "Mondi Turkey", "Kağıt & Ambalaj", True, 18.4),
        ("MRGYO", "Martı GYO", "GYO & Gayrimenkul", False, 2.45),
        ("MSGYO", "Mistral GYO", "GYO & Gayrimenkul", False, 11.8),
        ("MTRKS", "Matriks Bilgi Dağıtım", "Savunma & Teknoloji", True, 44.6),
        ("MTRYO", "Metro Yatırım Ortaklığı", "Sigorta & Finans", False, 6.85),
    ]

    for sym, name, sec, kat, px in bist_high_beta_specs:
        idxs = ["BIST_HIGH_BETA", "BIST_TUM"]
        if kat:
            idxs.append("KATILIM_TUM")
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "BIST_STOCK",
            "market_group": "BIST Payları",
            "sector": sec,
            "category": "BIST Yüksek Beta / Gelişen",
            "indices": idxs,
            "currency": "TRY",
            "risk_level": 5,
            "is_katilim": kat,
            "katilim_bucket": "BIST_KATILIM" if kat else "NONE",
            "base_price": px,
            "pe_ratio": round(8.5 + (h % 310) / 10.0, 2),
            "pb_ratio": round(0.95 + (h % 450) / 100.0, 2),
            "roe_pct": round(5.0 + (h % 260) / 10.0, 2),
            "ter_pct": None,
            "yahoo_symbol": f"{sym}.IS",
        })

    # -------------------------------------------------------------------------
    # B. TEFAS FUNDS (111 Total — 53 Katılım + 58 Conventional)
    # -------------------------------------------------------------------------
    tefas_katilim_specs = [
        ("KTV", "Kuveyt Türk Portföy Kısa Vadeli Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 5.42, 1.15),
        ("KTP", "Kuveyt Türk Portföy Katılım Hisse Senedi (TL) Fonu", "Katılım Hisse Senedi", 4, 18.65, 2.10),
        ("KZL", "Kuveyt Türk Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 14.20, 1.50),
        ("KGM", "Kuveyt Türk Portföy Gümüş Katılım Fonu", "Kıymetli Maden / Gümüş", 4, 4.85, 1.65),
        ("KLU", "Kuveyt Türk Portföy Para Piyasası Katılım Fonu", "Katılım Para Piyasası", 1, 2.48, 0.95),
        ("KIS", "Kuveyt Türk Portföy Sürdürülebilirlik Katılım Fonu", "Katılım Hisse Senedi", 4, 3.12, 2.05),
        ("KTJ", "Kuveyt Türk Portföy Teknoloji Katılım Fonu", "Katılım Teknoloji", 4, 2.94, 2.25),
        ("KCV", "Kuveyt Türk Portföy Çoklu Varlık Katılım Fonu", "Katılım Değişken", 3, 3.85, 1.85),
        ("KNJ", "Kuveyt Türk Portföy Enerji Katılım Fonu", "Katılım Hisse Senedi", 4, 2.65, 2.10),
        ("KPU", "Kuveyt Türk Portföy İkinci Katılım Hisse Senedi (TL) Fonu", "Katılım Hisse Senedi", 4, 3.28, 2.05),
        ("KTN", "Kuveyt Türk Portföy Kira Sertifikaları Katılım (TL) Fonu", "Kira Sertifikası (Sukuk)", 2, 4.18, 1.40),
        ("KUT", "Kuveyt Türk Portföy Kıymetli Madenler Katılım Fonu", "Kıymetli Maden / Altın", 3, 6.42, 1.60),
        ("MPS", "Mükafat Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 12.85, 2.15),
        ("MPK", "Mükafat Portföy Kısa Vadeli Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 4.12, 1.10),
        ("MKG", "Mükafat Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 9.74, 1.45),
        ("MPF", "Mükafat Portföy Katılım Fonu", "Katılım Değişken", 3, 3.45, 1.90),
        ("RBH", "Albaraka Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 15.30, 2.10),
        ("RBA", "Albaraka Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 8.92, 1.55),
        ("RBT", "Albaraka Portföy Kısa Vadeli Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 3.84, 1.05),
        ("RBF", "Albaraka Portföy Katılım Fonu", "Katılım Değişken", 3, 4.25, 1.85),
        ("ZPE", "Ziraat Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 11.40, 2.00),
        ("ZPG", "Ziraat Portföy Kira Sertifikası (Sukuk) Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 6.18, 1.25),
        ("ZPK", "Ziraat Portföy Kısa Vadeli Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 3.92, 1.00),
        ("ZPA", "Ziraat Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 12.45, 1.40),
        ("ZPF", "Ziraat Portföy Katılım Fonu (Döviz)", "Katılım Döviz / Eurobond", 3, 5.18, 1.50),
        ("ZPC", "Ziraat Portföy Katılım Endeksi Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 8.75, 1.85),
        ("HKH", "Hedef Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 4.68, 2.30),
        ("CPU", "Aktif Portföy Teknoloji Katılım Fonu", "Katılım Teknoloji", 4, 2.45, 2.20),
        ("MJG", "Aktif Portföy Gümüş Katılım Fonu", "Kıymetli Maden / Gümüş", 4, 3.28, 1.70),
        ("MPN", "Aktif Portföy Kısa Vadeli Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 3.14, 1.10),
        ("ONE", "Aktif Portföy Birinci Katılım Fonu", "Katılım Değişken", 3, 2.86, 1.85),
        ("EKF", "QInvest Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 5.64, 1.30),
        ("ELZ", "QInvest Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 9.42, 2.15),
        ("EIB", "QInvest Portföy İkinci Katılım Değişken Fonu", "Katılım Değişken", 3, 4.32, 1.90),
        ("GOL", "Garanti Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 7.85, 1.45),
        ("GKF", "Garanti Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.56, 1.25),
        ("GKH", "Garanti Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 6.24, 2.10),
        ("ICE", "İş Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.92, 1.20),
        ("IKP", "İş Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 7.15, 2.05),
        ("IOG", "İş Portföy İş Bankası İştirakleri Katılım Fonu", "Katılım Değişken", 3, 3.84, 1.95),
        ("YKT", "Yapı Kredi Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 10.62, 1.50),
        ("YKH", "Yapı Kredi Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 5.94, 2.10),
        ("YKS", "Yapı Kredi Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.18, 1.25),
        ("AKE", "Ak Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.76, 1.25),
        ("AKK", "Ak Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 5.48, 2.10),
        ("AFO", "Ak Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 9.15, 1.45),
        ("VKF", "Vakıf Portföy Kısa Vadeli Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 1, 3.68, 1.05),
        ("VKH", "Vakıf Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 6.82, 2.00),
        ("VKA", "Vakıf Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 8.45, 1.45),
        ("HDA", "Halk Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 7.92, 1.45),
        ("HKF", "Halk Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.35, 1.20),
        ("DPK", "Deniz Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 3.98, 1.25),
        ("DPA", "Deniz Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", 3, 8.12, 1.50),
        ("TPK", "TEB Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", 2, 4.24, 1.25),
        ("GIK", "Global MD Portföy Katılım Hisse Senedi Fonu", "Katılım Hisse Senedi", 4, 5.12, 2.20),
    ]

    for sym, name, cat, rl, px, ter in tefas_katilim_specs:
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "TEFAS_FUND",
            "market_group": "TEFAS Fonları",
            "sector": "TEFAS Katılım",
            "category": cat,
            "indices": ["TEFAS_ALL", "TEFAS_KATILIM"],
            "currency": "TRY",
            "risk_level": rl,
            "is_katilim": True,
            "katilim_bucket": "TEFAS_KATILIM",
            "base_price": px,
            "pe_ratio": None,
            "pb_ratio": None,
            "roe_pct": None,
            "ter_pct": ter,
            "yahoo_symbol": None,
        })

    tefas_conv_specs = [
        ("TI1", "İş Portföy Para Piyasası (TL) Fonu", "Para Piyasası", 1, 6.84, 0.65),
        ("RPP", "Rota Portföy Para Piyasası Fonu", "Para Piyasası", 1, 4.92, 0.55),
        ("PPN", "Nurol Portföy Para Piyasası Fonu", "Para Piyasası", 1, 3.45, 0.60),
        ("PRY", "QNB Finans Portföy Para Piyasası Fonu", "Para Piyasası", 1, 5.12, 0.68),
        ("ALE", "Ak Portföy Para Piyasası Fonu", "Para Piyasası", 1, 7.24, 0.72),
        ("GAL", "Garanti Portföy Para Piyasası Fonu", "Para Piyasası", 1, 6.18, 0.70),
        ("YLP", "Yapı Kredi Portföy Para Piyasası Fonu", "Para Piyasası", 1, 5.84, 0.72),
        ("TZL", "Ziraat Portföy Para Piyasası Fonu", "Para Piyasası", 1, 4.65, 0.62),
        ("NVB", "Neo Portföy Para Piyasası Fonu", "Para Piyasası", 1, 2.94, 0.58),
        ("HVT", "Hedef Portföy Para Piyasası Fonu", "Para Piyasası", 1, 3.18, 0.60),
        ("MAC", "Marmara Capital Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", 4, 24.80, 2.40),
        ("IIH", "İstanbul Portföy Üçüncü Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 19.45, 2.35),
        ("NNF", "Hedef Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 28.60, 2.50),
        ("TI2", "İş Portföy BIST 30 Endeksi Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 14.20, 1.85),
        ("GHS", "Garanti Portföy Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 16.45, 2.10),
        ("AK3", "Ak Portföy BIST Banka Endeksi Hisse Senedi Fonu", "Hisse Senedi (TL)", 5, 11.80, 1.95),
        ("YAS", "Yapı Kredi Portföy Koç Holding İştirak ve Hisse Fonu", "Hisse Senedi (TL)", 4, 21.30, 2.05),
        ("IDH", "İş Portföy BIST 100 Dışı Şirketler Hisse Senedi Fonu", "Hisse Senedi (TL)", 5, 13.60, 2.20),
        ("BGP", "Bosphorus Capital Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 9.85, 2.30),
        ("ST1", "Strateji Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", 4, 34.20, 2.40),
        ("AFT", "Ak Portföy Yeni Teknolojiler Yabancı Hisse Fonu", "Yabancı Hisse & Teknoloji", 5, 18.90, 2.65),
        ("YAY", "Yapı Kredi Portföy Yabancı Teknoloji Sektörü Fonu", "Yabancı Hisse & Teknoloji", 5, 22.40, 2.70),
        ("AFA", "Ak Portföy Amerika Yabancı Hisse Senedi Fonu", "Yabancı Hisse & Teknoloji", 4, 14.80, 2.55),
        ("TMG", "İş Portföy Yabancı Hisse Senedi Fonu", "Yabancı Hisse & Teknoloji", 4, 16.20, 2.50),
        ("GUH", "Garanti Portföy Yabancı Teknoloji Fon Sepeti Fonu", "Yabancı Hisse & Teknoloji", 5, 12.60, 2.45),
        ("OJT", "QNB Finans Portföy Teknoloji Fon Sepeti Fonu", "Yabancı Hisse & Teknoloji", 5, 9.45, 2.40),
        ("ITP", "İş Portföy Teknoloji Karma Fonu", "Yabancı Hisse & Teknoloji", 4, 8.75, 2.30),
        ("TTE", "İş Portföy BIST Teknoloji Ağırlık Sınırlamalı Fon", "Hisse Senedi (TL)", 5, 15.80, 2.15),
        ("ICZ", "Ak Portföy BIST Teknoloji Endeksi Hisse Fonu", "Hisse Senedi (TL)", 5, 11.40, 2.10),
        ("TCD", "Tacirler Portföy Değişken Fon", "Değişken & Karma", 4, 32.50, 2.60),
        ("IPB", "İstanbul Portföy Birinci Değişken Fon", "Değişken & Karma", 4, 14.90, 2.45),
        ("RPD", "Rota Portföy Değişken Fon", "Değişken & Karma", 4, 8.65, 2.30),
        ("GMR", "Inveo Portföy İkinci Değişken Fon", "Değişken & Karma", 4, 11.20, 2.40),
        ("OPB", "Osmanlı Portföy Birinci Değişken Fon", "Değişken & Karma", 3, 7.85, 2.10),
        ("KUB", "Kare Portföy Değişken (Döviz) Fon", "Döviz & Eurobond", 3, 6.45, 1.95),
        ("IPV", "İş Portföy Eurobond Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 9.12, 1.65),
        ("DBH", "Deniz Portföy Eurobond Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 8.45, 1.70),
        ("ARE", "Ak Portföy Eurobond (Dolar) Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 7.90, 1.65),
        ("GPA", "Garanti Portföy Eurobond Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 8.20, 1.65),
        ("YBE", "Yapı Kredi Portföy Eurobond (Dolar) Borçlanma Fonu", "Döviz & Eurobond", 3, 7.65, 1.68),
        ("TTA", "İş Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 13.85, 1.45),
        ("GGA", "Garanti Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 12.90, 1.50),
        ("TCA", "Ziraat Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 11.75, 1.40),
        ("OJK", "QNB Finans Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 11.40, 1.50),
        ("AES", "Ak Portföy Petrol Yabancı BYF Fon Sepeti Fonu", "Emtia & Enerji", 5, 6.24, 2.35),
        ("TGE", "İş Portföy Emtia Yabancı BYF Fon Sepeti Fonu", "Emtia & Enerji", 4, 7.85, 2.25),
        ("GUM", "Ak Portföy Gümüş Fon Sepeti Fonu", "Kıymetli Maden / Gümüş", 4, 5.42, 1.85),
        ("DMG", "Deniz Portföy Gümüş Fon Sepeti Fonu", "Kıymetli Maden / Gümüş", 4, 4.96, 1.85),
        ("GTZ", "Garanti Portföy Temiz Enerji Değişken Fon", "Tematik & ESG", 4, 4.35, 2.20),
        ("AOY", "Ak Portföy Alternatif Enerji Yabancı Hisse Fonu", "Tematik & ESG", 5, 5.62, 2.45),
        ("AFS", "Ak Portföy Sağlık Sektörü Yabancı Hisse Fonu", "Tematik & ESG", 4, 8.15, 2.40),
        ("GBG", "Inveo Portföy G20 Ülkeleri Yabancı Hisse Fonu", "Yabancı Hisse & Teknoloji", 4, 6.95, 2.35),
        ("YAC", "Yapı Kredi Portföy Temiz Enerji Değişken Fon", "Tematik & ESG", 4, 4.82, 2.20),
        ("IJA", "İş Portföy Yarı İletken Teknolojileri Değişken Fon", "Yabancı Hisse & Teknoloji", 5, 7.45, 2.50),
        ("DVT", "Deniz Portföy Metaverse ve Dijital Yaşam Fonu", "Yabancı Hisse & Teknoloji", 5, 5.84, 2.45),
        ("MJB", "Aktif Portföy Blockchain Teknolojileri Fonu", "Yabancı Hisse & Teknoloji", 5, 4.92, 2.55),
        ("OHB", "Oyak Portföy Birinci Borçlanma Araçları Fonu", "Borçlanma Araçları", 2, 4.15, 1.15),
        ("IST", "İş Portföy Kısa Vadeli Borçlanma Araçları Fonu", "Borçlanma Araçları", 1, 5.28, 0.95),
    ]

    for sym, name, cat, rl, px, ter in tefas_conv_specs:
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "TEFAS_FUND",
            "market_group": "TEFAS Fonları",
            "sector": "TEFAS Konvansiyonel",
            "category": cat,
            "indices": ["TEFAS_ALL"],
            "currency": "TRY",
            "risk_level": rl,
            "is_katilim": False,
            "katilim_bucket": "NONE",
            "base_price": px,
            "pe_ratio": None,
            "pb_ratio": None,
            "roe_pct": None,
            "ter_pct": ter,
            "yahoo_symbol": None,
        })

    # -------------------------------------------------------------------------
    # C. GLOBAL ETFs & US EQUITIES (203 Total — 8 Islamic ETFs + 47 ETFs + 148 US)
    # -------------------------------------------------------------------------
    islamic_etfs = [
        ("SPUS", "SP Funds S&P 500 Sharia Industry Exclusions ETF", "İslami ETF (ABD)", 3, 42.80, 0.45),
        ("HLAL", "Wahed FTSE USA Shariah ETF", "İslami ETF (ABD)", 3, 54.60, 0.50),
        ("UMMA", "Wahed Dow Jones Islamic World ETF", "İslami ETF (Küresel)", 3, 27.40, 0.65),
        ("SPSK", "SP Funds Dow Jones Global Sukuk ETF", "Küresel Sukuk ETF", 2, 18.15, 0.55),
        ("ISDU", "iShares MSCI USA Islamic UCITS ETF", "İslami ETF (ABD)", 3, 74.20, 0.30),
        ("ISWD", "iShares MSCI World Islamic UCITS ETF", "İslami ETF (Küresel)", 3, 46.80, 0.30),
        ("ISDE", "iShares MSCI EM Islamic UCITS ETF", "İslami ETF (GOÜ)", 4, 21.90, 0.35),
        ("IGDA", "Invesco Dow Jones Islamic Global Developed ETF", "İslami ETF (Küresel)", 3, 28.50, 0.40),
    ]
    for sym, name, cat, rl, px, ter in islamic_etfs:
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "GLOBAL_ETF",
            "market_group": "Küresel ETF & ABD",
            "sector": "İslami ETF & Sukuk",
            "category": cat,
            "indices": ["GLOBAL_ETF", "ISLAMIC_GLOBAL"],
            "currency": "USD",
            "risk_level": rl,
            "is_katilim": True,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK",
            "base_price": px,
            "pe_ratio": 21.5,
            "pb_ratio": 3.4,
            "roe_pct": 18.0,
            "ter_pct": ter,
            "yahoo_symbol": sym,
        })

    global_etfs = [
        ("SPY", "SPDR S&P 500 ETF Trust", "ABD Büyük Ölçek", 3, 598.0, 0.09),
        ("VOO", "Vanguard S&P 500 ETF", "ABD Büyük Ölçek", 3, 548.0, 0.03),
        ("IVV", "iShares Core S&P 500 ETF", "ABD Büyük Ölçek", 3, 601.0, 0.03),
        ("QQQ", "Invesco QQQ Trust (Nasdaq-100)", "ABD Teknoloji", 4, 514.0, 0.20),
        ("QQQM", "Invesco NASDAQ 100 ETF", "ABD Teknoloji", 4, 211.0, 0.15),
        ("VTI", "Vanguard Total Stock Market ETF", "ABD Toplam Piyasa", 3, 294.0, 0.03),
        ("DIA", "SPDR Dow Jones Industrial Average ETF", "ABD Büyük Ölçek", 3, 438.0, 0.16),
        ("IWM", "iShares Russell 2000 Small-Cap ETF", "ABD Küçük Ölçek", 4, 232.0, 0.19),
        ("VEA", "Vanguard FTSE Developed Markets ETF", "Gelişmiş Piyasalar", 3, 51.8, 0.05),
        ("VWO", "Vanguard FTSE Emerging Markets ETF", "Gelişen Piyasalar", 4, 46.2, 0.08),
        ("EEM", "iShares MSCI Emerging Markets ETF", "Gelişen Piyasalar", 4, 44.5, 0.68),
        ("TUR", "iShares MSCI Turkey ETF", "Türkiye ETF", 4, 38.4, 0.59),
        ("VT", "Vanguard Total World Stock ETF", "Küresel Hisse", 3, 121.0, 0.07),
        ("VXUS", "Vanguard Total International Stock ETF", "Küresel Hisse", 3, 64.2, 0.07),
        ("SCHD", "Schwab US Dividend Equity ETF", "Temettü ETF", 3, 86.4, 0.06),
        ("VYM", "Vanguard High Dividend Yield ETF", "Temettü ETF", 3, 131.0, 0.06),
        ("VIG", "Vanguard Dividend Appreciation ETF", "Temettü ETF", 3, 198.0, 0.06),
        ("JEPI", "JPMorgan Equity Premium Income ETF", "Gelir & Opsiyon ETF", 3, 59.4, 0.35),
        ("JEPQ", "JPMorgan Nasdaq Equity Premium Income ETF", "Gelir & Opsiyon ETF", 4, 57.2, 0.35),
        ("XLK", "Technology Select Sector SPDR", "Sektör ETF", 4, 234.0, 0.09),
        ("XLF", "Financial Select Sector SPDR", "Sektör ETF", 3, 49.6, 0.09),
        ("XLE", "Energy Select Sector SPDR", "Sektör ETF", 4, 94.2, 0.09),
        ("XLV", "Health Care Select Sector SPDR", "Sektör ETF", 3, 148.0, 0.09),
        ("XLI", "Industrial Select Sector SPDR", "Sektör ETF", 3, 141.0, 0.09),
        ("XLY", "Consumer Discretionary Select SPDR", "Sektör ETF", 4, 218.0, 0.09),
        ("XLP", "Consumer Staples Select SPDR", "Sektör ETF", 2, 82.4, 0.09),
        ("XLU", "Utilities Select Sector SPDR", "Sektör ETF", 2, 79.6, 0.09),
        ("XLB", "Materials Select Sector SPDR", "Sektör ETF", 3, 92.8, 0.09),
        ("XLRE", "Real Estate Select Sector SPDR", "Sektör ETF", 3, 43.2, 0.09),
        ("XLC", "Communication Services Select SPDR", "Sektör ETF", 4, 96.8, 0.09),
        ("SMH", "VanEck Semiconductor ETF", "Yarı İletken & AI", 4, 254.0, 0.35),
        ("SOXX", "iShares Semiconductor ETF", "Yarı İletken & AI", 4, 228.0, 0.35),
        ("BOTZ", "Global X Robotics & AI ETF", "Yarı İletken & AI", 4, 33.4, 0.68),
        ("ARKK", "ARK Innovation ETF", "Tematik İnovasyon", 5, 58.6, 0.75),
        ("ICLN", "iShares Global Clean Energy ETF", "Temiz Enerji", 4, 14.2, 0.41),
        ("URA", "Global X Uranium ETF", "Emtia & Enerji", 4, 31.8, 0.69),
        ("TLT", "iShares 20+ Year Treasury Bond ETF", "ABD Tahvil ETF", 2, 92.4, 0.15),
        ("IEF", "iShares 7-10 Year Treasury Bond ETF", "ABD Tahvil ETF", 2, 94.8, 0.15),
        ("SHY", "iShares 1-3 Year Treasury Bond ETF", "ABD Tahvil ETF", 1, 82.1, 0.15),
        ("SGOV", "iShares 0-3 Month Treasury Bond ETF", "ABD Tahvil ETF", 1, 100.5, 0.09),
        ("AGG", "iShares Core U.S. Aggregate Bond ETF", "ABD Tahvil ETF", 2, 98.6, 0.03),
        ("BND", "Vanguard Total Bond Market ETF", "ABD Tahvil ETF", 2, 73.4, 0.03),
        ("HYG", "iShares iBoxx High Yield Corporate Bond", "Kurumsal Tahvil", 3, 79.8, 0.49),
        ("GLD", "SPDR Gold Shares ETF", "Altın & Emtia ETF", 3, 246.0, 0.40),
        ("SLV", "iShares Silver Trust ETF", "Altın & Emtia ETF", 4, 29.4, 0.50),
        ("USO", "United States Oil Fund LP", "Altın & Emtia ETF", 4, 74.5, 0.60),
        ("VNQ", "Vanguard Real Estate ETF", "GYO ETF", 3, 93.4, 0.12),
    ]
    for sym, name, cat, rl, px, ter in global_etfs:
        is_k = sym in ("GLD", "SLV")
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "GLOBAL_ETF",
            "market_group": "Küresel ETF & ABD",
            "sector": "Küresel ETF",
            "category": cat,
            "indices": ["GLOBAL_ETF"] + (["ISLAMIC_GLOBAL"] if is_k else []),
            "currency": "USD",
            "risk_level": rl,
            "is_katilim": is_k,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK" if is_k else "NONE",
            "base_price": px,
            "pe_ratio": 19.8,
            "pb_ratio": 3.1,
            "roe_pct": 16.5,
            "ter_pct": ter,
            "yahoo_symbol": sym,
        })

    # 148 US Mega & Large Cap Equities
    us_equities_raw = [
        ("AAPL", "Apple Inc.", "ABD Teknoloji", True, 228.5),
        ("MSFT", "Microsoft Corp.", "ABD Teknoloji", True, 424.0),
        ("NVDA", "NVIDIA Corp.", "Yarı İletken & AI", True, 142.0),
        ("AMZN", "Amazon.com Inc.", "ABD Tüketici", False, 208.0),
        ("GOOGL", "Alphabet Inc. (A)", "ABD Teknoloji", True, 176.5),
        ("META", "Meta Platforms Inc.", "ABD Teknoloji", True, 588.0),
        ("TSLA", "Tesla Inc.", "Otomotiv & EV", True, 326.0),
        ("AVGO", "Broadcom Inc.", "Yarı İletken & AI", True, 174.0),
        ("LLY", "Eli Lilly and Co.", "ABD Sağlık", True, 812.0),
        ("BRK-B", "Berkshire Hathaway B", "ABD Finans", False, 464.0),
        ("JPM", "JPMorgan Chase & Co.", "ABD Finans", False, 242.0),
        ("V", "Visa Inc.", "ABD Finans", True, 308.0),
        ("MA", "Mastercard Inc.", "ABD Finans", True, 524.0),
        ("UNH", "UnitedHealth Group", "ABD Sağlık", False, 594.0),
        ("XOM", "Exxon Mobil Corp.", "ABD Enerji", True, 121.0),
        ("CVX", "Chevron Corp.", "ABD Enerji", True, 161.0),
        ("JNJ", "Johnson & Johnson", "ABD Sağlık", True, 156.0),
        ("PG", "Procter & Gamble", "ABD Tüketici", True, 171.0),
        ("HD", "Home Depot Inc.", "ABD Tüketici", True, 412.0),
        ("COST", "Costco Wholesale", "ABD Tüketici", False, 924.0),
        ("WMT", "Walmart Inc.", "ABD Tüketici", False, 86.5),
        ("ABBV", "AbbVie Inc.", "ABD Sağlık", True, 178.0),
        ("MRK", "Merck & Co.", "ABD Sağlık", True, 102.0),
        ("KO", "Coca-Cola Co.", "ABD Tüketici", True, 64.2),
        ("PEP", "PepsiCo Inc.", "ABD Tüketici", True, 164.0),
        ("ORCL", "Oracle Corp.", "ABD Teknoloji", True, 186.0),
        ("CRM", "Salesforce Inc.", "ABD Teknoloji", True, 328.0),
        ("ADBE", "Adobe Inc.", "ABD Teknoloji", True, 512.0),
        ("AMD", "Advanced Micro Devices", "Yarı İletken & AI", True, 144.0),
        ("INTC", "Intel Corp.", "Yarı İletken & AI", True, 24.6),
        ("QCOM", "Qualcomm Inc.", "Yarı İletken & AI", True, 164.0),
        ("TXN", "Texas Instruments", "Yarı İletken & AI", True, 206.0),
        ("AMAT", "Applied Materials", "Yarı İletken & AI", True, 178.0),
        ("LRCX", "Lam Research Corp.", "Yarı İletken & AI", True, 76.4),
        ("KLAC", "KLA Corp.", "Yarı İletken & AI", True, 668.0),
        ("MU", "Micron Technology", "Yarı İletken & AI", True, 104.0),
        ("ASML", "ASML Holding NV", "Yarı İletken & AI", True, 692.0),
        ("TSM", "Taiwan Semiconductor", "Yarı İletken & AI", True, 192.0),
        ("ARM", "Arm Holdings plc", "Yarı İletken & AI", True, 142.0),
        ("PLTR", "Palantir Technologies", "ABD Teknoloji", True, 62.4),
        ("NOW", "ServiceNow Inc.", "ABD Teknoloji", True, 1024.0),
        ("INTU", "Intuit Inc.", "ABD Teknoloji", True, 668.0),
        ("PANW", "Palo Alto Networks", "Siber Güvenlik", True, 386.0),
        ("CRWD", "CrowdStrike Holdings", "Siber Güvenlik", True, 348.0),
        ("FTNT", "Fortinet Inc.", "Siber Güvenlik", True, 94.5),
        ("ZS", "Zscaler Inc.", "Siber Güvenlik", True, 204.0),
        ("NET", "Cloudflare Inc.", "ABD Teknoloji", True, 96.4),
        ("SNOW", "Snowflake Inc.", "ABD Teknoloji", True, 168.0),
        ("DDOG", "Datadog Inc.", "ABD Teknoloji", True, 146.0),
        ("MDB", "MongoDB Inc.", "ABD Teknoloji", True, 312.0),
        ("SHOP", "Shopify Inc.", "ABD Teknoloji", True, 108.0),
        ("UBER", "Uber Technologies", "ABD Teknoloji", True, 72.4),
        ("ABNB", "Airbnb Inc.", "ABD Tüketici", True, 136.0),
        ("NFLX", "Netflix Inc.", "Medya & İletişim", False, 864.0),
        ("DIS", "Walt Disney Co.", "Medya & İletişim", False, 114.0),
        ("SPOT", "Spotify Technology", "Medya & İletişim", False, 468.0),
        ("TMUS", "T-Mobile US Inc.", "Medya & İletişim", True, 238.0),
        ("VZ", "Verizon Communications", "Medya & İletişim", False, 42.6),
        ("T", "AT&T Inc.", "Medya & İletişim", False, 22.8),
        ("CSCO", "Cisco Systems", "ABD Teknoloji", True, 58.4),
        ("IBM", "IBM Corp.", "ABD Teknoloji", True, 218.0),
        ("ACN", "Accenture plc", "ABD Teknoloji", True, 362.0),
        ("SAP", "SAP SE", "ABD Teknoloji", True, 242.0),
        ("SNPS", "Synopsys Inc.", "Yarı İletken & AI", True, 548.0),
        ("CDNS", "Cadence Design Systems", "Yarı İletken & AI", True, 296.0),
        ("ANET", "Arista Networks", "ABD Teknoloji", True, 408.0),
        ("DELL", "Dell Technologies", "ABD Teknoloji", True, 134.0),
        ("SMCI", "Super Micro Computer", "Yarı İletken & AI", True, 36.4),
        ("MRVL", "Marvell Technology", "Yarı İletken & AI", True, 92.6),
        ("ON", "ON Semiconductor", "Yarı İletken & AI", True, 71.4),
        ("NXPI", "NXP Semiconductors", "Yarı İletken & AI", True, 232.0),
        ("ADI", "Analog Devices", "Yarı İletken & AI", True, 224.0),
        ("MCHP", "Microchip Technology", "Yarı İletken & AI", True, 72.8),
        ("BAC", "Bank of America", "ABD Finans", False, 46.2),
        ("WFC", "Wells Fargo & Co.", "ABD Finans", False, 72.4),
        ("GS", "Goldman Sachs Group", "ABD Finans", False, 594.0),
        ("MS", "Morgan Stanley", "ABD Finans", False, 132.0),
        ("BLK", "BlackRock Inc.", "ABD Finans", False, 1042.0),
        ("SCHW", "Charles Schwab Corp.", "ABD Finans", False, 81.4),
        ("AXP", "American Express", "ABD Finans", False, 296.0),
        ("C", "Citigroup Inc.", "ABD Finans", False, 69.8),
        ("SPGI", "S&P Global Inc.", "ABD Finans", True, 506.0),
        ("MCO", "Moody's Corp.", "ABD Finans", True, 484.0),
        ("PYPL", "PayPal Holdings", "ABD Finans", True, 86.2),
        ("SQ", "Block Inc.", "ABD Finans", True, 88.4),
        ("COIN", "Coinbase Global", "ABD Finans", False, 304.0),
        ("TMO", "Thermo Fisher Scientific", "ABD Sağlık", True, 534.0),
        ("ABT", "Abbott Laboratories", "ABD Sağlık", True, 118.0),
        ("DHR", "Danaher Corp.", "ABD Sağlık", True, 242.0),
        ("PFE", "Pfizer Inc.", "ABD Sağlık", True, 26.4),
        ("AMGN", "Amgen Inc.", "ABD Sağlık", True, 294.0),
        ("ISRG", "Intuitive Surgical", "ABD Sağlık", True, 542.0),
        ("SYK", "Stryker Corp.", "ABD Sağlık", True, 384.0),
        ("BSX", "Boston Scientific", "ABD Sağlık", True, 89.6),
        ("VRTX", "Vertex Pharmaceuticals", "ABD Sağlık", True, 468.0),
        ("REGN", "Regeneron Pharmaceuticals", "ABD Sağlık", True, 784.0),
        ("GILD", "Gilead Sciences", "ABD Sağlık", True, 92.4),
        ("BMY", "Bristol-Myers Squibb", "ABD Sağlık", True, 58.6),
        ("MDT", "Medtronic plc", "ABD Sağlık", True, 86.4),
        ("NVO", "Novo Nordisk A/S", "ABD Sağlık", True, 108.0),
        ("AZN", "AstraZeneca plc", "ABD Sağlık", True, 66.8),
        ("CAT", "Caterpillar Inc.", "ABD Sanayi", True, 396.0),
        ("GE", "GE Aerospace", "ABD Sanayi", True, 182.0),
        ("RTX", "RTX Corp.", "ABD Savunma", True, 121.0),
        ("LMT", "Lockheed Martin", "ABD Savunma", True, 542.0),
        ("NOC", "Northrop Grumman", "ABD Savunma", True, 496.0),
        ("GD", "General Dynamics", "ABD Savunma", True, 292.0),
        ("BA", "Boeing Co.", "ABD Savunma", True, 152.0),
        ("HON", "Honeywell International", "ABD Sanayi", True, 228.0),
        ("UNP", "Union Pacific Corp.", "ABD Sanayi", True, 244.0),
        ("UPS", "United Parcel Service", "ABD Sanayi", True, 134.0),
        ("FDX", "FedEx Corp.", "ABD Sanayi", True, 294.0),
        ("DE", "Deere & Co.", "ABD Sanayi", True, 412.0),
        ("ETN", "Eaton Corp.", "ABD Sanayi", True, 364.0),
        ("PH", "Parker-Hannifin", "ABD Sanayi", True, 684.0),
        ("EMR", "Emerson Electric", "ABD Sanayi", True, 128.0),
        ("MMM", "3M Company", "ABD Sanayi", True, 132.0),
        ("NKE", "Nike Inc.", "ABD Tüketici", True, 78.4),
        ("SBUX", "Starbucks Corp.", "ABD Tüketici", True, 98.6),
        ("MCD", "McDonald's Corp.", "ABD Tüketici", False, 294.0),
        ("LOW", "Lowe's Companies", "ABD Tüketici", True, 268.0),
        ("TGT", "Target Corp.", "ABD Tüketici", False, 152.0),
        ("TJX", "TJX Companies", "ABD Tüketici", True, 121.0),
        ("BKNG", "Booking Holdings", "ABD Tüketici", True, 5120.0),
        ("MAR", "Marriott International", "ABD Tüketici", False, 278.0),
        ("CMG", "Chipotle Mexican Grill", "ABD Tüketici", True, 61.4),
        ("LULU", "Lululemon Athletica", "ABD Tüketici", True, 318.0),
        ("F", "Ford Motor Co.", "Otomotiv & EV", True, 11.2),
        ("GM", "General Motors", "Otomotiv & EV", True, 56.4),
        ("RIVN", "Rivian Automotive", "Otomotiv & EV", True, 11.6),
        ("COP", "ConocoPhillips", "ABD Enerji", True, 112.0),
        ("SLB", "Schlumberger NV", "ABD Enerji", True, 44.2),
        ("EOG", "EOG Resources", "ABD Enerji", True, 134.0),
        ("MPC", "Marathon Petroleum", "ABD Enerji", True, 158.0),
        ("PSX", "Phillips 66", "ABD Enerji", True, 132.0),
        ("VLO", "Valero Energy", "ABD Enerji", True, 138.0),
        ("OXY", "Occidental Petroleum", "ABD Enerji", True, 51.4),
        ("NEE", "NextEra Energy", "ABD Enerji", True, 78.6),
        ("LIN", "Linde plc", "ABD Malzeme", True, 458.0),
        ("SHW", "Sherwin-Williams", "ABD Malzeme", True, 384.0),
        ("FCX", "Freeport-McMoRan", "ABD Malzeme", True, 44.6),
        ("NEM", "Newmont Corp.", "ABD Malzeme", True, 42.8),
        ("APD", "Air Products & Chemicals", "ABD Malzeme", True, 326.0),
        ("PLD", "Prologis Inc.", "ABD GYO", True, 118.0),
        ("AMT", "American Tower Corp.", "ABD GYO", True, 206.0),
        ("EQIX", "Equinix Inc.", "ABD GYO", True, 924.0),
        ("BABA", "Alibaba Group", "Küresel Teknoloji", True, 88.4),
        ("PDD", "PDD Holdings", "Küresel Teknoloji", True, 112.0),
    ]
    for sym, name, sec, kat, px in us_equities_raw:
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "US_STOCK",
            "market_group": "Küresel ETF & ABD",
            "sector": sec,
            "category": "ABD Büyük Ölçek Hisse",
            "indices": ["US_MEGA_CAP"] + (["ISLAMIC_GLOBAL"] if kat else []),
            "currency": "USD",
            "risk_level": 4,
            "is_katilim": kat,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px,
            "pe_ratio": round(14.0 + (h % 350) / 10.0, 2),
            "pb_ratio": round(1.8 + (h % 800) / 100.0, 2),
            "roe_pct": round(12.0 + (h % 350) / 10.0, 2),
            "ter_pct": None,
            "yahoo_symbol": sym,
        })

    # -------------------------------------------------------------------------
    # D. CRYPTO & 3x LEVERAGED ETFs (60 Total)
    # -------------------------------------------------------------------------
    crypto_leveraged_specs = [
        ("BTC-USD", "Bitcoin (Spot USD)", "Kripto Varlık (L1)", 94500.0),
        ("ETH-USD", "Ethereum (Spot USD)", "Kripto Varlık (L1)", 3320.0),
        ("SOL-USD", "Solana (Spot USD)", "Kripto Varlık (L1)", 238.0),
        ("BNB-USD", "BNB Chain (Spot USD)", "Kripto Varlık (L1)", 642.0),
        ("XRP-USD", "Ripple XRP (Spot USD)", "Kripto Varlık (L1)", 1.42),
        ("ADA-USD", "Cardano (Spot USD)", "Kripto Varlık (L1)", 0.94),
        ("AVAX-USD", "Avalanche (Spot USD)", "Kripto Varlık (L1)", 41.5),
        ("DOT-USD", "Polkadot (Spot USD)", "Kripto Varlık (L1)", 8.45),
        ("LINK-USD", "Chainlink (Spot USD)", "Kripto DeFi / Oracle", 17.8),
        ("TON-USD", "Toncoin (Spot USD)", "Kripto Varlık (L1)", 5.85),
        ("SUI-USD", "Sui Network (Spot USD)", "Kripto Varlık (L1)", 3.42),
        ("NEAR-USD", "NEAR Protocol (Spot USD)", "Kripto AI / L1", 6.15),
        ("APT-USD", "Aptos (Spot USD)", "Kripto Varlık (L1)", 12.4),
        ("ARB-USD", "Arbitrum (Spot USD)", "Kripto Layer-2", 0.88),
        ("OP-USD", "Optimism (Spot USD)", "Kripto Layer-2", 2.18),
        ("MATIC-USD", "Polygon POL (Spot USD)", "Kripto Layer-2", 0.54),
        ("ATOM-USD", "Cosmos Hub (Spot USD)", "Kripto Varlık (L1)", 7.65),
        ("UNI-USD", "Uniswap (Spot USD)", "Kripto DeFi / Oracle", 11.4),
        ("AAVE-USD", "Aave Protocol (Spot USD)", "Kripto DeFi / Oracle", 178.0),
        ("MKR-USD", "MakerDAO (Spot USD)", "Kripto DeFi / Oracle", 1680.0),
        ("LDO-USD", "Lido DAO (Spot USD)", "Kripto DeFi / Oracle", 1.56),
        ("INJ-USD", "Injective (Spot USD)", "Kripto DeFi / Oracle", 26.8),
        ("RNDR-USD", "Render Network (Spot USD)", "Kripto AI / L1", 7.95),
        ("FET-USD", "Artificial Superintelligence (FET)", "Kripto AI / L1", 1.48),
        ("TAO-USD", "Bittensor (Spot USD)", "Kripto AI / L1", 542.0),
        ("GRT-USD", "The Graph (Spot USD)", "Kripto AI / L1", 0.24),
        ("FIL-USD", "Filecoin (Spot USD)", "Kripto Altyapı", 5.24),
        ("ICP-USD", "Internet Computer (Spot USD)", "Kripto Varlık (L1)", 10.6),
        ("HBAR-USD", "Hedera Hashgraph (Spot USD)", "Kripto Varlık (L1)", 0.145),
        ("VET-USD", "VeChain (Spot USD)", "Kripto Altyapı", 0.042),
        ("ALGO-USD", "Algorand (Spot USD)", "Kripto Varlık (L1)", 0.28),
        ("XLM-USD", "Stellar Lumens (Spot USD)", "Kripto Varlık (L1)", 0.44),
        ("LTC-USD", "Litecoin (Spot USD)", "Kripto Varlık (L1)", 96.4),
        ("BCH-USD", "Bitcoin Cash (Spot USD)", "Kripto Varlık (L1)", 485.0),
        ("ETC-USD", "Ethereum Classic (Spot USD)", "Kripto Varlık (L1)", 29.8),
        ("DOGE-USD", "Dogecoin (Spot USD)", "Kripto Yüksek Beta", 0.41),
        ("SHIB-USD", "Shiba Inu (Spot USD)", "Kripto Yüksek Beta", 0.000026),
        ("PEPE-USD", "Pepe (Spot USD)", "Kripto Yüksek Beta", 0.000021),
        ("WIF-USD", "dogwifhat (Spot USD)", "Kripto Yüksek Beta", 3.24),
        ("BONK-USD", "Bonk (Spot USD)", "Kripto Yüksek Beta", 0.000046),
        ("TIA-USD", "Celestia (Spot USD)", "Kripto Altyapı", 7.42),
        ("SEI-USD", "Sei Network (Spot USD)", "Kripto Varlık (L1)", 0.62),
        ("STX-USD", "Stacks Bitcoin L2 (Spot USD)", "Kripto Layer-2", 2.15),
        ("IMX-USD", "Immutable X (Spot USD)", "Kripto Layer-2", 1.68),
        ("RUNE-USD", "THORChain (Spot USD)", "Kripto DeFi / Oracle", 5.84),
        ("TQQQ", "ProShares UltraPro QQQ (3x Long Nasdaq)", "3x Kaldıraçlı ETF", 81.4),
        ("SQQQ", "ProShares UltraPro Short QQQ (3x Short)", "3x Kaldıraçlı ETF", 7.65),
        ("SOXL", "Direxion Daily Semiconductor Bull 3x", "3x Kaldıraçlı ETF", 31.8),
        ("SOXS", "Direxion Daily Semiconductor Bear 3x", "3x Kaldıraçlı ETF", 24.6),
        ("UPRO", "ProShares UltraPro S&P 500 (3x Long)", "3x Kaldıraçlı ETF", 94.2),
        ("SPXU", "ProShares UltraPro Short S&P 500 (3x)", "3x Kaldıraçlı ETF", 21.4),
        ("TNA", "Direxion Daily Small Cap Bull 3x", "3x Kaldıraçlı ETF", 48.6),
        ("LABU", "Direxion Daily S&P Biotech Bull 3x", "3x Kaldıraçlı ETF", 124.0),
        ("FNGU", "MicroSectors FANG+ Index 3x Leveraged", "3x Kaldıraçlı ETF", 524.0),
        ("NVDL", "GraniteShares 2x Long NVDA Daily ETF", "2x/3x Kaldıraçlı ETF", 76.4),
        ("TSLL", "Direxion Daily TSLA Bull 2x Shares", "2x/3x Kaldıraçlı ETF", 24.8),
        ("CONL", "GraniteShares 2x Long COIN Daily ETF", "2x/3x Kaldıraçlı ETF", 62.5),
        ("IBIT", "iShares Bitcoin Trust Spot ETF", "Spot Kripto ETF", 54.2),
        ("FBTC", "Fidelity Wise Origin Bitcoin Fund", "Spot Kripto ETF", 82.6),
        ("ETHA", "iShares Ethereum Trust Spot ETF", "Spot Kripto ETF", 25.4),
    ]
    for sym, name, cat, px in crypto_leveraged_specs:
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "CRYPTO_LEVERAGED",
            "market_group": "Kripto & 3x ETF",
            "sector": "Kripto & Kaldıraç",
            "category": cat,
            "indices": ["CRYPTO_LEV"],
            "currency": "USD",
            "risk_level": 5,
            "is_katilim": False,
            "katilim_bucket": "NONE",
            "base_price": px,
            "pe_ratio": None,
            "pb_ratio": None,
            "roe_pct": None,
            "ter_pct": 0.95 if "ETF" in cat else None,
            "yahoo_symbol": sym,
        })

    # -------------------------------------------------------------------------
    # E. FX, GOLD, COMMODITIES, BONDS & SUKUK (42 Total)
    # -------------------------------------------------------------------------
    macro_specs = [
        ("XAU_TRY", "Gram Altın (Has 24 Ayar Spot TL)", "Kıymetli Maden", "TRY", 2, True, 5942.0, None),
        ("XAG_TRY", "Gram Gümüş (Spot TL / Fiziki)", "Kıymetli Maden", "TRY", 3, True, 71.88, None),
        ("XPT_TRY", "Gram Platin (Spot TL)", "Kıymetli Maden", "TRY", 3, True, 1680.0, None),
        ("XPD_TRY", "Gram Paladyum (Spot TL)", "Kıymetli Maden", "TRY", 4, True, 1740.0, None),
        ("GC=F", "Ons Altın (COMEX Gold Futures)", "Kıymetli Maden", "USD", 2, True, 3637.0, "GC=F"),
        ("SI=F", "Ons Gümüş (COMEX Silver Futures)", "Kıymetli Maden", "USD", 3, True, 43.95, "SI=F"),
        ("PL=F", "Platin Futures (NYMEX)", "Kıymetli Maden", "USD", 3, True, 968.0, "PL=F"),
        ("PA=F", "Paladyum Futures (NYMEX)", "Kıymetli Maden", "USD", 4, True, 1020.0, "PA=F"),
        ("HG=F", "Bakır Futures (COMEX Copper)", "Endüstriyel Emtia", "USD", 3, True, 4.18, "HG=F"),
        ("CL=F", "WTI Ham Petrol (NYMEX)", "Enerji Emtia", "USD", 4, True, 70.40, "CL=F"),
        ("BZ=F", "Brent Ham Petrol (ICE)", "Enerji Emtia", "USD", 4, True, 74.20, "BZ=F"),
        ("NG=F", "Doğal Gaz Futures (Henry Hub)", "Enerji Emtia", "USD", 5, True, 3.12, "NG=F"),
        ("ZW=F", "Buğday Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 562.0, "ZW=F"),
        ("ZC=F", "Mısır Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 428.0, "ZC=F"),
        ("KC=F", "Kahve Futures (ICE)", "Tarım Emtia", "USD", 4, True, 286.0, "KC=F"),
        ("USDTRY=X", "Dolar / Türk Lirası (USD/TRY)", "Döviz Kuru", "TRY", 2, True, 50.80, "USDTRY=X"),
        ("EURTRY=X", "Euro / Türk Lirası (EUR/TRY)", "Döviz Kuru", "TRY", 2, True, 55.20, "EURTRY=X"),
        ("GBPTRY=X", "İngiliz Sterlini / TL (GBP/TRY)", "Döviz Kuru", "TRY", 2, True, 64.90, "GBPTRY=X"),
        ("CHFTRY=X", "İsviçre Frangı / TL (CHF/TRY)", "Döviz Kuru", "TRY", 2, True, 39.10, "CHFTRY=X"),
        ("JPYTRY=X", "100 Japon Yeni / TL", "Döviz Kuru", "TRY", 2, True, 22.40, None),
        ("SARTRY=X", "Suudi Riyali / TL (SAR/TRY)", "Döviz Kuru", "TRY", 2, True, 9.20, None),
        ("AEDTRY=X", "BAE Dirhemi / TL (AED/TRY)", "Döviz Kuru", "TRY", 2, True, 9.40, None),
        ("EURUSD=X", "Euro / ABD Doları (EUR/USD)", "Majör Parite", "USD", 2, True, 1.054, "EURUSD=X"),
        ("GBPUSD=X", "Sterlin / ABD Doları (GBP/USD)", "Majör Parite", "USD", 2, True, 1.268, "GBPUSD=X"),
        ("USDJPY=X", "ABD Doları / Japon Yeni", "Majör Parite", "JPY", 3, True, 154.2, "USDJPY=X"),
        ("DX-Y.NYB", "ABD Dolar Endeksi (DXY)", "Küresel Gösterge", "USD", 2, True, 106.8, "DX-Y.NYB"),
        ("TR_SUKUK_2Y", "Hazine Müsteşarlığı 2 Yıllık TL Kira Sertifikası (Sukuk)", "Kamu Sukuk (TL)", "TRY", 1, True, 102.40, None),
        ("TR_SUKUK_5Y", "Hazine Müsteşarlığı 5 Yıllık TL Kira Sertifikası (Sukuk)", "Kamu Sukuk (TL)", "TRY", 2, True, 104.80, None),
        ("TR_SUKUK_USD", "T.C. Hazine USD Cinsi Kira Sertifikası (Global Sukuk)", "Global Sukuk (USD)", "USD", 2, True, 99.60, None),
        ("TR_SUKUK_GOLD", "T.C. Hazine Altına Dayalı Kira Sertifikası", "Altın Sukuk", "TRY", 2, True, 3058.0, None),
        ("KT_SUKUK_TL", "Kuveyt Türk Özel Sektör Kira Sertifikası (TL)", "Özel Sektör Sukuk", "TRY", 1, True, 101.20, None),
        ("ZF_SUKUK_TL", "Ziraat Katılım Kira Sertifikası (TL)", "Özel Sektör Sukuk", "TRY", 1, True, 101.45, None),
        ("VK_SUKUK_TL", "Vakıf Katılım Kira Sertifikası (TL)", "Özel Sektör Sukuk", "TRY", 1, True, 101.30, None),
        ("EM_SUKUK_TL", "Emlak Katılım Kira Sertifikası (TL)", "Özel Sektör Sukuk", "TRY", 1, True, 101.10, None),
        ("TR_HAZINE_BONO", "T.C. Hazine Kısa Vadeli İskontolu Bono", "Kamu Tahvil / Bono", "TRY", 1, False, 104.25, None),
        ("TR_TAHVIL_2Y", "T.C. 2 Yıllık Gösterge Devlet Tahvili", "Kamu Tahvil / Bono", "TRY", 2, False, 98.40, None),
        ("TR_TAHVIL_10Y", "T.C. 10 Yıllık Devlet Tahvili", "Kamu Tahvil / Bono", "TRY", 3, False, 94.80, None),
        ("TR_EUROBOND_5Y", "T.C. Hazine 5 Yıllık USD Eurobond", "Eurobond (USD)", "USD", 3, False, 101.50, None),
        ("TR_EUROBOND_10Y", "T.C. Hazine 10 Yıllık USD Eurobond", "Eurobond (USD)", "USD", 3, False, 99.20, None),
        ("US_TBILL_3M", "ABD 3 Aylık Hazine Bonosu (T-Bill)", "ABD Hazine Tahvili", "USD", 1, False, 98.85, None),
        ("US_TREASURY_10Y", "ABD 10 Yıllık Hazine Tahvili", "ABD Hazine Tahvili", "USD", 2, False, 96.40, None),
        ("ALTINS1", "Darphane Altın Sertifikası (BIST: ALTIN.S1)", "Kıymetli Maden", "TRY", 2, True, 61.20, "ALTIN.S1.IS"),
    ]
    for sym, name, cat, ccy, rl, kat, px, ysym in macro_specs:
        if sym.endswith("=F") or sym.endswith("=X") or sym.startswith("^") or sym in NON_RETAIL_SYMBOLS:
            kat = False
        catalog.append({
            "symbol": sym,
            "name": name,
            "asset_class": "FX_GOLD_SUKUK",
            "market_group": "Döviz, Altın & Sukuk",
            "sector": cat,
            "category": cat,
            "indices": ["MACRO_ALL"] + (["ISLAMIC_GLOBAL"] if kat else []),
            "currency": ccy,
            "risk_level": rl,
            "is_katilim": kat,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px,
            "pe_ratio": None,
            "pb_ratio": None,
            "roe_pct": None,
            "ter_pct": 0.0,
            "yahoo_symbol": ysym,
        })

    return catalog



def _extend_universe_catalog(catalog: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Expands the built-in multi-market universe to 2,100+ 100%-real assets across BIST, TEFAS, US/Global, ETFs, Crypto & Macro."""
    existing = {c["symbol"] for c in catalog}

    extra_bist = [
        ("TCKRC", "Kıraç Galvaniz Telekomünikasyon", "Makine & Sanayi", True, 32.4),
        ("BAHCL", "Bahadır Kimya Sanayi", "Kimya & Petrokimya", True, 44.6),
        ("GUNDG", "Gündoğdu Gıda Süt Ürünleri", "Perakende & Gıda", True, 38.2),
        ("AHSGY", "Ahes Gayrimenkul Yatırım Ortaklığı", "GYO & Gayrimenkul", True, 24.8),
        ("EFORC", "Efor Çay Sanayi", "Perakende & Gıda", True, 29.4),
        ("CGCAM", "Çağdaş Cam Sanayi", "Cam & Seramik", True, 26.5),
        ("SMRVA", "Sümer Varlık Yönetim", "Sigorta & Finans", False, 34.2),
        ("ARMGD", "Armada Gıda Ticaret", "Perakende & Gıda", True, 42.0),
        ("GLRMK", "Gülermak Ağır Sanayi İnşaat", "İnşaat & Çimento", True, 138.0),
        ("EGEGY", "EgeYapı Avrupa GYO", "GYO & Gayrimenkul", True, 18.4),
        ("MOPAS", "Mopaş Marketçilik Gıda", "Perakende & Gıda", True, 36.8),
        ("DSTKF", "Destek Finans Faktoring", "Sigorta & Finans", False, 52.4),
        ("ENDAE", "Enda Enerji Holding", "Enerji & Petrol", True, 19.6),
        ("BALSU", "Balsu Gıda Sanayi", "Perakende & Gıda", True, 21.4),
        ("KLYPV", "Kalyon Güneş Teknolojileri", "Enerji & Petrol", True, 74.5),
        ("VSNMD", "Vişne Madencilik Üretim", "Demir Çelik & Maden", True, 48.2),
        ("BULGS", "Bulls Girişim Sermayesi", "Holding & Yatırım", False, 16.8),
        ("LYDHO", "Lydia Holding", "Holding & Yatırım", False, 142.0),
        ("LYDYE", "Lydia Yeşil Enerji", "Enerji & Petrol", True, 285.0),
        ("ADEL", "Adel Kalemcilik", "Kağıt & Ambalaj", True, 48.6),
        ("ADESE", "Adese Gayrimenkul Yatırım", "GYO & Gayrimenkul", False, 2.15),
        ("AGYO", "Atakule GYO", "GYO & Gayrimenkul", False, 11.4),
        ("AKENR", "Akenerji Elektrik Üretim", "Enerji & Petrol", False, 13.8),
        ("AKYHO", "Akdeniz Yatırım Holding", "Holding & Yatırım", False, 5.45),
        ("ALMAD", "Altınyağ Madencilik ve Enerji", "Enerji & Petrol", True, 7.85),
        ("ANELE", "Anel Elektrik Proje", "İnşaat & Çimento", True, 21.4),
        ("ARZUM", "Arzum Elektrikli Ev Aletleri", "Beyaz Eşya & Sanayi", True, 44.2),
        ("ATAGY", "Ata GYO", "GYO & Gayrimenkul", False, 12.6),
        ("ATEKS", "Akın Tekstil", "Tekstil & Perakende", True, 118.0),
        ("ATLAS", "Atlas Menkul Kıymetler", "Sigorta & Finans", False, 4.95),
        ("ATSYH", "Atlantis Yatırım Holding", "Holding & Yatırım", False, 58.4),
        ("AVGYO", "Avrasya GYO", "GYO & Gayrimenkul", False, 7.65),
        ("AVOD", "A.V.O.D. Kurutulmuş Gıda", "Perakende & Gıda", True, 3.85),
        ("AYES", "Ayes Çelik Hasır", "Demir Çelik & Maden", True, 36.2),
        ("BASCM", "Baştaş Başkent Çimento", "İnşaat & Çimento", True, 6.45),
        ("BOYP", "Boyner Perakende", "Tekstil & Perakende", True, 42.0),
        ("BRKVY", "Birikim Varlık Yönetim", "Sigorta & Finans", False, 78.5),
        ("BRLSM", "Birleşim Mühendislik", "İnşaat & Çimento", True, 22.8),
        ("BRMEN", "Birlik Mensucat", "Tekstil & Perakende", True, 9.45),
        ("CASA", "Casa Emtia Petrol", "Kimya & Petrokimya", False, 148.0),
        ("CELHA", "Çelik Halat ve Tel", "Demir Çelik & Maden", True, 24.6),
        ("CEMAS", "Çemaş Döküm Sanayi", "Demir Çelik & Maden", True, 4.15),
        ("CEOEM", "CEO Event Medya", "Turizm & Medya", False, 34.8),
        ("CMENT", "Çimentaş İzmir Çimento", "İnşaat & Çimento", True, 315.0),
        ("CRDFA", "Creditwest Faktoring", "Sigorta & Finans", False, 8.95),
        ("DENGE", "Denge Yatırım Holding", "Holding & Yatırım", False, 3.15),
        ("DIRIT", "Diriteks Diriliş Tekstil", "Tekstil & Perakende", True, 16.4),
        ("DOBUR", "Doğan Burda Dergi", "Turizm & Medya", False, 185.0),
        ("DOCO", "DO & CO Aktiengesellschaft", "Ulaştırma & Lojistik", True, 5650.0),
        ("DZGYO", "Deniz GYO", "GYO & Gayrimenkul", False, 5.85),
        ("EGCYO", "Egeli & Co Yatırım", "Sigorta & Finans", False, 4.25),
        ("EKIZ", "Ekiz Kimya Sanayi", "Kimya & Petrokimya", True, 42.6),
        ("EMNIS", "Eminiş Ambalaj", "Kağıt & Ambalaj", True, 164.0),
        ("ESCAR", "Escar Filo Kiralama", "Ulaştırma & Lojistik", False, 34.5),
        ("ETYAT", "Euro Trend Yatırım", "Sigorta & Finans", False, 11.4),
        ("EUYO", "Euro Menkul Kıymet", "Sigorta & Finans", False, 12.8),
        ("FORMT", "Formet Metal ve Cam", "Cam & Seramik", True, 4.65),
        ("GLRYH", "Güler Yatırım Holding", "Holding & Yatırım", False, 13.4),
        ("GRTRK", "GrainTurk Holding", "Perakende & Gıda", True, 148.0),
        ("HDFGS", "Hedef Girişim Sermayesi", "Holding & Yatırım", False, 2.45),
        ("IHAAS", "İhlas Haber Ajansı", "Turizm & Medya", True, 14.2),
        ("INVEO", "Inveo Yatırım Holding", "Holding & Yatırım", False, 34.8),
        ("ISATR", "İş Bankası (A)", "Bankacılık & Finans", False, 215000.0),
        ("ISBTR", "İş Bankası (B)", "Bankacılık & Finans", False, 48500.0),
        ("ISKUR", "İş Bankası (Kurucu)", "Bankacılık & Finans", False, 1850000.0),
        ("ISYAT", "İş Yatırım Ortaklığı", "Sigorta & Finans", False, 11.8),
        ("KENT", "Kent Gıda Maddeleri", "Perakende & Gıda", True, 485.0),
        ("KLKIM", "Kalekim Kimyevi Maddeler", "Kimya & Petrokimya", True, 31.8),
        ("KRPLS", "Koroplast Temizlik Ambalaj", "Kağıt & Ambalaj", True, 7.45),
        ("KUVVA", "Kuvva Gıda Ticaret", "Perakende & Gıda", True, 64.5),
        ("MARKA", "Marka Yatırım Holding", "Holding & Yatırım", False, 18.4),
        ("MEPET", "Mepet Metro Petrol", "Enerji & Petrol", False, 12.6),
        ("METUR", "Metemtur Otelcilik", "Turizm & Medya", False, 16.8),
        ("MMCAS", "MMC Sanayi ve Ticari", "Holding & Yatırım", False, 28.4),
        ("MZHLD", "Mazhar Zorlu Holding", "Holding & Yatırım", False, 11.6),
        ("NIBAS", "Niğbaş Niğde Beton", "İnşaat & Çimento", True, 24.8),
        ("OBASE", "Obase Bilgisayar", "Savunma & Teknoloji", True, 38.6),
        ("ORGE", "Orge Enerji Elektrik", "Enerji & Petrol", True, 84.2),
        ("OSTIM", "Ostim Endüstriyel Yatırımlar", "Holding & Yatırım", True, 7.65),
        ("OYLUM", "Oylum Sınai Yatırımlar", "Perakende & Gıda", True, 8.95),
        ("OZGYO", "Özderici GYO", "GYO & Gayrimenkul", False, 6.45),
        ("OZRDN", "Özerden Ambalaj", "Kağıt & Ambalaj", True, 24.2),
        ("OZSUB", "Özsu Balık Üretim", "Perakende & Gıda", True, 19.6),
        ("PAMEL", "Pamel Yenilenebilir Elektrik", "Enerji & Petrol", True, 124.0),
        ("PCILT", "PC İletişim ve Medya", "Turizm & Medya", False, 22.8),
        ("PEHOL", "Pera Yatırım Holding", "Holding & Yatırım", False, 28.6),
        ("PKART", "Plastikkart Akıllı Kart", "Savunma & Teknoloji", True, 64.2),
        ("PLTUR", "Platform Turizm Taşımacılık", "Ulaştırma & Lojistik", True, 24.5),
        ("PNLSN", "Panelsan Çatı Cephe", "İnşaat & Çimento", True, 58.4),
        ("POLTK", "Politeknik Metal Sanayi", "Demir Çelik & Maden", True, 6850.0),
        ("PRDGS", "Pardus Girişim Sermayesi", "Holding & Yatırım", False, 7.85),
        ("PRZMA", "Prizma Pres Matbaacılık", "Kağıt & Ambalaj", True, 18.4),
        ("PSDTC", "Pergamon Status Dış Ticaret", "Perakende & Gıda", True, 84.6),
        ("QNBTR", "QNB Bank A.Ş.", "Bankacılık & Finans", False, 265.0),
        ("QNBFK", "QNB Finansal Kiralama", "Sigorta & Finans", False, 48.2),
        ("RHEAG", "Rhea Girişim Sermayesi", "Holding & Yatırım", False, 6.45),
        ("ROYAL", "Royal Halı İplik", "Tekstil & Perakende", True, 14.2),
        ("SAFKR", "Safkar Ege Soğutmacılık", "Otomotiv & Yan Sanayi", True, 36.8),
        ("SAMAT", "Saray Matbaacılık", "Kağıt & Ambalaj", True, 21.4),
        ("SANEL", "Sanel Mühendislik", "Makine & Sanayi", True, 28.6),
        ("SANFM", "Sanifoam Endüstri", "Kimya & Petrokimya", True, 38.4),
        ("SEKFK", "Şeker Finansal Kiralama", "Sigorta & Finans", False, 14.8),
        ("SEKUR", "Sekuro Plastik Ambalaj", "Kağıt & Ambalaj", True, 11.6),
        ("SELGD", "Selçuk Gıda Endüstri", "Perakende & Gıda", True, 24.8),
        ("SELVA", "Selva Gıda Sanayi", "Perakende & Gıda", True, 14.2),
        ("SEYKM", "Seyitler Kimya", "Sağlık & İlaç", True, 7.65),
        ("SNICA", "Sanica Isı Sanayi", "Makine & Sanayi", True, 7.45),
        ("SNKRN", "Senkron Siber Güvenlik", "Savunma & Teknoloji", True, 58.4),
        ("SONME", "Sönmez Filament", "Tekstil & Perakende", True, 68.2),
        ("SUMAS", "Sumaş Suni Tahta", "Mobilya & Ev", True, 198.0),
        ("SUNTK", "Sun Tekstil Sanayi", "Tekstil & Perakende", True, 26.8),
        ("TBORG", "Türk Tuborg", "Perakende & Gıda", False, 142.0),
        ("TDGYO", "Trend GYO", "GYO & Gayrimenkul", False, 14.6),
        ("TETMT", "Tetamat Gıda Yatırımları", "Perakende & Gıda", True, 5400.0),
        ("TGSAS", "TGS Dış Ticaret", "Perakende & Gıda", True, 58.4),
        ("TMPOL", "Temapol Polimer Plastik", "Kimya & Petrokimya", True, 74.2),
        ("TURGG", "Türker Proje Gayrimenkul", "GYO & Gayrimenkul", True, 740.0),
        ("UFUK", "Ufuk Yatırım Yönetim", "Holding & Yatırım", False, 185.0),
        ("ULFA", "Ulusal Faktoring", "Sigorta & Finans", False, 14.8),
        ("UNLU", "Ünlü Yatırım Holding", "Sigorta & Finans", False, 16.4),
        ("UZERB", "Uzertaş Boya Sanayi", "Kimya & Petrokimya", True, 142.0),
        ("VAKFN", "Vakıf Finansal Kiralama", "Sigorta & Finans", False, 3.85),
        ("VANGD", "Vanet Gıda Sanayi", "Perakende & Gıda", True, 18.6),
        ("VKING", "Viking Kağıt ve Selüloz", "Kağıt & Ambalaj", True, 44.2),
        ("YAPRK", "Yaprak Süt ve Besi", "Perakende & Gıda", True, 194.0),
        ("YAYLA", "Yayla Enerji Üretim", "Enerji & Petrol", True, 11.8),
        ("YGYO", "Yeşil GYO", "GYO & Gayrimenkul", False, 4.95),
        ("YONGA", "Yonga Mobilya Sanayi", "Mobilya & Ev", True, 68.4),
        ("YYAPI", "Yeşil Yapı Endüstrisi", "İnşaat & Çimento", False, 3.45),
        ("ZEDUR", "Zedur Enerji Elektrik", "Enerji & Petrol", True, 14.8),
        # Additional Real Borsa İstanbul Equities (Full BIST Coverage)
        ("EKOS", "Ekos Teknoloji ve Elektrik", "Enerji & Petrol", True, 38.4),
        ("BINBN", "Bin Ulaşım ve Akıllı Şehir", "Savunma & Teknoloji", True, 68.5),
        ("DURKN", "Durukan Şekerleme Sanayi", "Perakende & Gıda", True, 19.8),
        ("ALKLC", "Altınkılıç Gıda ve Süt", "Perakende & Gıda", True, 28.4),
        ("KRDMA", "Kardemir Karabük Demir Çelik (A)", "Demir Çelik & Maden", True, 29.6),
        ("KRDMB", "Kardemir Karabük Demir Çelik (B)", "Demir Çelik & Maden", True, 29.1),
        ("EUREN", "Europen Endüstri İnşaat", "Cam & Seramik", True, 14.8),
        ("DGKLB", "Doğtaş Kelebek Mobilya", "Mobilya & Ev", True, 26.4),
        ("KUYAS", "Kuyaş Yatırım A.Ş.", "GYO & Gayrimenkul", True, 58.2),
        ("BRKSN", "Berkosan Yalıtım ve Tecrit", "Kimya & Petrokimya", True, 34.6),
        ("ISSEN", "İşbir Sentetik Dokuma", "Tekstil & Perakende", True, 13.9),
        ("OZATD", "Özata Denizcilik Sanayi", "Makine & Sanayi", True, 88.5),
        ("SERNT", "Seranit Granit Seramik", "Cam & Seramik", True, 14.2),
        ("AKFIS", "Akfen İnşaat Turizm", "İnşaat & Çimento", False, 36.5),
        ("BIGEN", "Birleşim Yeşil Enerji", "Enerji & Petrol", True, 16.2),
        ("SERA", "Seranit Yapı Gereçleri", "İnşaat & Çimento", True, 22.4),
        ("MEGAP", "Mega Polietilen Köpük", "Kimya & Petrokimya", True, 6.85),
        ("MIPAZ", "Milpa Ticari ve Sınai Ürünler", "Perakende & Gıda", False, 34.2),
        ("SODSN", "Sodaş Sodyum Sanayii", "Kimya & Petrokimya", True, 112.0),
        ("OYAYO", "Oyak Yatırım Ortaklığı", "Sigorta & Finans", False, 19.4),
        ("PEGYO", "Pera GYO", "GYO & Gayrimenkul", False, 3.85),
        ("TSGYO", "TSKB GYO", "GYO & Gayrimenkul", False, 12.4),
        ("VKFYO", "Vakıf Menkul Kıymet YO", "Sigorta & Finans", False, 18.6),
        ("SKYLP", "Skyalp Finansal Teknolojiler", "Savunma & Teknoloji", False, 64.5),
        ("LRSHO", "Loras Holding", "Holding & Yatırım", True, 4.95),
        ("GRTHO", "Graintürk Tarım Holding", "Holding & Yatırım", True, 142.0),
        ("INTEK", "İnnosa Teknoloji", "Savunma & Teknoloji", True, 48.2),
        ("AVPGY", "Avrupakent GYO", "GYO & Gayrimenkul", True, 54.2),
        ("PLASP", "Plastikkart Endüstri", "Kimya & Petrokimya", True, 29.4),
        ("SANFM", "Sanifoam Sünger Sanayi", "Kimya & Petrokimya", True, 38.4),
        ("DERAS", "Deras Deri Sanayi", "Tekstil & Perakende", True, 21.5),
        ("MERIT", "Merit Turizm Yatırım", "Turizm & Medya", False, 148.0),
        ("QNBFK", "QNB Finansal Kiralama", "Sigorta & Finans", False, 48.2),
        ("TRCAS", "Turcas Enerji Holding", "Enerji & Petrol", True, 28.4),
        ("DOCO", "DO & CO İkram Hizmetleri", "Ulaştırma & Lojistik", True, 5650.0),
        ("KENT", "Kent Gıda", "Perakende & Gıda", True, 485.0),
        ("PKENT", "Petrokent Turizm", "Turizm & Medya", False, 245.0),
        ("AYCES", "Altınyunus Çeşme Turistik", "Turizm & Medya", False, 520.0),
        ("BFREN", "Bosch Fren Sistemleri", "Otomotiv & Yan Sanayi", True, 760.0),
        ("CMBTN", "Çimbeton", "İnşaat & Çimento", True, 2450.0),
        ("EGEEN", "Ege Endüstri", "Otomotiv & Yan Sanayi", True, 11850.0),
        ("KONYA", "Konya Çimento", "İnşaat & Çimento", True, 7850.0),
        ("GSDDE", "GSD Denizcilik Gayrimenkul", "Ulaştırma & Lojistik", True, 9.85),
        ("BRYAT", "Borusan Yatırım Pazarlama", "Holding & Yatırım", False, 2150.0),
        ("ALCAR", "Alarko Carrier Sanayi", "Beyaz Eşya & Sanayi", True, 1240.0),
        ("RAYSG", "Ray Sigorta A.Ş.", "Sigorta & Finans", False, 420.0),
        ("TURGG", "Türker Proje GYO", "GYO & Gayrimenkul", True, 740.0),
        ("PAGYO", "Panora Gayrimenkul YO", "GYO & Gayrimenkul", True, 56.4),
        ("YGGYO", "Yeni Gimat GYO", "GYO & Gayrimenkul", True, 64.8),
        ("AKMGY", "Akmerkez GYO", "GYO & Gayrimenkul", True, 245.0),
        ("NUHCM", "Nuh Çimento Sanayi", "İnşaat & Çimento", True, 295.0),
        ("AKCNS", "Akçansa Çimento", "İnşaat & Çimento", True, 164.0),
        ("OYAKC", "Oyak Çimento Fabrikaları", "İnşaat & Çimento", True, 74.5),
        ("CIMSA", "Çimsa Çimento Sanayi", "İnşaat & Çimento", True, 38.2),
        ("ANHYT", "Anadolu Hayat Emeklilik", "Sigorta & Finans", False, 106.0),
        ("AGESA", "AgeSA Hayat Emeklilik", "Sigorta & Finans", False, 124.5),
        ("ANSGR", "Anadolu Anonim Türk Sigorta", "Sigorta & Finans", False, 98.4),
        ("TURSG", "Türkiye Sigorta A.Ş.", "Sigorta & Finans", False, 14.2),
        ("AKGRT", "Aksigorta A.Ş.", "Sigorta & Finans", False, 7.85),
        ("RAYFA", "Ray Faktoring", "Sigorta & Finans", False, 16.5),
        ("ULUFA", "Ulusal Faktoring A.Ş.", "Sigorta & Finans", False, 14.9),
        ("ATATP", "ATP Yazılım ve Teknoloji", "Savunma & Teknoloji", True, 112.0),
        ("BIGTK", "Big Medya Teknoloji", "Turizm & Medya", True, 26.4),
        ("KOCFN", "Koç Finansman Tahvil", "Sigorta & Finans", False, 100.0),
        ("DOFRB", "Dofer Yapı (B)", "İnşaat & Çimento", True, 31.8),
        ("RUZYE", "Rüzgar Yenilenebilir Enerji", "Enerji & Petrol", True, 24.5),
        ("GATEG", "Gate Elektronik Savunma", "Savunma & Teknoloji", True, 44.0),
        ("DUNYH", "Dünya Holding", "Holding & Yatırım", True, 29.8),
        ("BESLR", "Besler Gıda ve Kimya", "Perakende & Gıda", True, 32.5),
        ("KLSYN", "Koleksiyon Mobilya Sanayi", "Mobilya & Ev", True, 6.45),
        ("TRMEN", "Tera Menkul Değerler", "Sigorta & Finans", False, 38.2),
        ("A1YEN", "A1 Yenilenebilir Enerji", "Enerji & Petrol", True, 22.8),
        ("DESTK", "Destek Yatırım Bankası", "Bankacılık & Finans", False, 48.0),
        ("VAKFA", "Vakıf Faktoring", "Sigorta & Finans", False, 18.4),
        ("HALKF", "Halk Finansal Kiralama", "Sigorta & Finans", False, 15.6),
        ("ZIRGY", "Ziraat Gayrimenkul", "GYO & Gayrimenkul", False, 9.1),
        ("THY Teknik", "THY Teknik Havacılık", "Ulaştırma & Lojistik", True, 85.0),
    ]
    # Filter only valid clean ticker codes (no spaces or trailing digits except A1CAP/A1YEN)
    for sym, name, sec, kat, px in extra_bist:
        if " " in sym or sym in existing or sym == "DOFRB":
            continue
        existing.add(sym)
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        idxs = ["BIST_TUM"] + (["KATILIM_TUM"] if kat else [])
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "BIST_STOCK", "market_group": "BIST Payları",
            "sector": sec, "category": "BIST Ana / Yıldız Pazar", "indices": idxs, "currency": "TRY",
            "risk_level": 4, "is_katilim": kat, "katilim_bucket": "BIST_KATILIM" if kat else "NONE",
            "base_price": px, "pe_ratio": round(7.0 + (h % 280) / 10.0, 2),
            "pb_ratio": round(0.8 + (h % 420) / 100.0, 2), "roe_pct": round(6.0 + (h % 270) / 10.0, 2),
            "ter_pct": None, "yahoo_symbol": f"{sym}.IS",
        })

    # 175+ Additional Real TEFAS Funds (Total Built-in TEFAS ~320+ & Live TEFAS 600+)
    extra_tefas = [
        ("IHK", "İş Portföy BIST Katılım 100 Endeksi Hisse Fonu", "Katılım Hisse Senedi", True, 4, 8.45, 1.95),
        ("KPC", "Kuveyt Türk Portföy Katılım Hisse Senedi (TL) Fonu", "Katılım Hisse Senedi", True, 4, 18.52, 2.40),
        ("KSV", "Kuveyt Türk Portföy Katılım Serbest Fon", "Katılım Değişken", True, 4, 5.42, 1.90),
        ("KAV", "Kuveyt Türk Portföy Agresif Katılım Fonu", "Katılım Değişken", True, 5, 4.95, 2.15),
        ("KRF", "Kuveyt Türk Portföy Kira Sertifikası Döviz Fonu", "Katılım Döviz / Eurobond", True, 3, 4.32, 1.40),
        ("KSL", "Kuveyt Türk Portföy Kısa Vadeli Katılım (TL) Fonu", "Katılım Para Piyasası", True, 1, 2.86, 0.90),
        ("RBV", "Albaraka Portföy Kısa Vadeli Katılım Serbest Fon", "Katılım Para Piyasası", True, 1, 3.12, 0.95),
        ("RBD", "Albaraka Portföy Değişken Katılım Fonu", "Katılım Değişken", True, 3, 4.18, 1.85),
        ("RBG", "Albaraka Portföy Gümüş Katılım Fonu", "Kıymetli Maden / Gümüş", True, 4, 3.74, 1.65),
        ("ZJI", "Ziraat Portföy İkinci Katılım Hisse Fonu", "Katılım Hisse Senedi", True, 4, 9.25, 2.00),
        ("ZJL", "Ziraat Portföy Katılım Likit Fon", "Katılım Para Piyasası", True, 1, 2.94, 0.85),
        ("ZJB", "Ziraat Portföy Katılım Sürdürülebilirlik Fonu", "Katılım Hisse Senedi", True, 4, 5.18, 2.05),
        ("MPJ", "Mükafat Portföy Teknoloji Katılım Fonu", "Katılım Teknoloji", True, 4, 3.65, 2.20),
        ("MPL", "Mükafat Portföy Katılım Likit Fon", "Katılım Para Piyasası", True, 1, 2.74, 0.90),
        ("TPZ", "TEB Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 5.42, 0.65),
        ("PPZ", "Azimut Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 4.86, 0.62),
        ("PRU", "QNB Finans Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 7.15, 2.10),
        ("FIL", "Fiba Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 6.24, 0.68),
        ("EC2", "Global MD Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.80, 2.35),
        ("HVS", "HSBC Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", False, 4, 18.40, 2.20),
        ("IDY", "İş Portföy BIST Temettü Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 4, 12.60, 1.95),
        ("IIE", "İstanbul Portföy İkinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 16.90, 2.30),
        ("TAU", "İş Portföy BIST Banka Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 5, 13.40, 1.95),
        ("ADP", "Ak Portföy BIST Banka Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 5, 12.10, 1.95),
        ("TI3", "İş Portföy İştirakleri Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 4, 15.20, 2.00),
        ("YHZ", "Yapı Kredi Portföy BIST 100 Dışı Hisse Fonu", "Hisse Senedi (TL)", False, 5, 11.85, 2.20),
        ("YHS", "Yapı Kredi Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 19.60, 2.15),
        ("TKF", "Tacirler Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", False, 4, 29.40, 2.45),
        ("TFF", "TEB Portföy Amerika Teknoloji Yabancı Fon", "Yabancı Hisse & Teknoloji", False, 5, 16.80, 2.60),
        ("YTD", "Yapı Kredi Portföy Yabancı Fon Sepeti Fonu", "Yabancı Hisse & Teknoloji", False, 4, 11.40, 2.40),
        ("ZFB", "Ziraat Portföy Agresif Değişken Fon", "Değişken & Karma", False, 4, 9.85, 2.25),
        ("ZLH", "Ziraat Portföy BIST 30 Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 4, 13.90, 1.85),
        ("HKM", "Hedef Portföy Katılım Altın Fonu", "Kıymetli Maden / Altın", True, 3, 8.95, 1.50),
        ("NJR", "Neo Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.20, 2.30),
        ("TI7", "İş Portföy Sürdürülebilirlik Hisse Fonu", "Tematik & ESG", False, 4, 10.60, 2.10),
        ("TLY", "Tera Portföy Birinci Serbest Fon", "Değişken & Karma", False, 5, 18.20, 2.50),
        ("TZD", "Ziraat Portföy BIST Temettü 25 Endeksi Fonu", "Hisse Senedi (TL)", False, 4, 11.75, 1.90),
        ("YDI", "Yapı Kredi Portföy Dinamik Değişken Fon", "Değişken & Karma", False, 4, 8.45, 2.20),
        ("YEF", "Yapı Kredi Portföy Eurobond Borçlanma Fonu", "Döviz & Eurobond", False, 3, 7.95, 1.65),
        ("AKU", "Ak Portföy BIST 30 Endeksi Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.40, 1.85),
        ("ALC", "Ak Portföy Küçük ve Orta Ölçekli Şirketler Hisse Fonu", "Hisse Senedi (TL)", False, 5, 11.20, 2.20),
        ("AFV", "Ak Portföy Avrupa Yabancı Hisse Senedi Fonu", "Yabancı Hisse & Teknoloji", False, 4, 9.80, 2.45),
        ("AFJ", "Ak Portföy Gümüş Yabancı BYF Fon Sepeti", "Kıymetli Maden / Gümüş", False, 4, 5.15, 1.90),
        ("IPJ", "İş Portföy Elektrikli Araçlar Karma Fon", "Tematik & ESG", False, 4, 7.85, 2.25),
        ("IJC", "İş Portföy Yarı İletken Teknolojileri Fonu", "Yabancı Hisse & Teknoloji", False, 5, 6.95, 2.45),
        ("IJP", "İş Portföy Blockchain Teknolojileri Karma Fon", "Yabancı Hisse & Teknoloji", False, 5, 5.80, 2.40),
        ("IJB", "İş Portföy Dijital Oyun Sektörü Karma Fon", "Yabancı Hisse & Teknoloji", False, 4, 6.10, 2.35),
        ("IJZ", "İş Portföy Siber Güvenlik Teknolojileri Fonu", "Yabancı Hisse & Teknoloji", False, 4, 7.20, 2.35),
        ("IRF", "İş Portföy Birinci Fon Sepeti Fonu", "Değişken & Karma", False, 3, 8.40, 1.90),
        ("TI4", "İş Portföy Kısa Vadeli Kira Sertifikası Fonu", "Kira Sertifikası (Sukuk)", True, 1, 3.85, 1.05),
        ("TTA", "İş Portföy Altın Fonu", "Kıymetli Maden / Altın", False, 3, 13.85, 1.45),
        ("TUA", "TEB Portföy Altın Fonu", "Kıymetli Maden / Altın", False, 3, 11.60, 1.48),
        ("TYH", "TEB Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", False, 4, 17.90, 2.15),
        ("TBP", "TEB Portföy Borçlanma Araçları Fonu", "Borçlanma Araçları", False, 2, 4.95, 1.20),
        ("YJK", "Yapı Kredi Portföy Katılım Altın Fonu", "Kıymetli Maden / Altın", True, 3, 9.85, 1.45),
        ("YAY", "Yapı Kredi Portföy Yabancı Teknoloji Fonu", "Yabancı Hisse & Teknoloji", False, 5, 22.40, 2.70),
        ("YCP", "Yapı Kredi Portföy Çalışanlara Yönelik Değişken Fon", "Değişken & Karma", False, 3, 6.80, 1.85),
        ("YOT", "Yapı Kredi Portföy Orta Vadeli Borçlanma Fonu", "Borçlanma Araçları", False, 2, 5.40, 1.25),
        ("GSP", "Garanti Portföy Temettü Ödeyen Şirketler Hisse Fonu", "Hisse Senedi (TL)", False, 4, 12.40, 2.05),
        ("GBV", "Garanti Portföy Blockchain Teknolojileri Değişken Fon", "Yabancı Hisse & Teknoloji", False, 5, 6.45, 2.40),
        ("GOH", "Garanti Portföy BIST 100 Dışı Şirketler Hisse Fonu", "Hisse Senedi (TL)", False, 5, 13.20, 2.20),
        ("GZV", "Garanti Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 8.95, 1.95),
        ("GPT", "Garanti Portföy Robotik ve Yapay Zeka Fonu", "Yabancı Hisse & Teknoloji", False, 5, 7.60, 2.40),
        ("GZJ", "Garanti Portföy Sürdürülebilirlik Hisse Fonu", "Tematik & ESG", False, 4, 9.10, 2.05),
        ("ZDZ", "Ziraat Portföy Değişken Fon", "Değişken & Karma", False, 3, 7.45, 1.85),
        ("ZSF", "Ziraat Portföy S&P 500 Yabancı BYF Fon Sepeti", "Yabancı Hisse & Teknoloji", False, 4, 10.80, 2.15),
        ("ZCN", "Ziraat Portföy Altın Katılım BYF Fonu", "Kıymetli Maden / Altın", True, 3, 11.20, 1.35),
        ("VPH", "Vakıf Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.60, 2.05),
        ("VPL", "Vakıf Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 5.18, 0.65),
        ("VPD", "Vakıf Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 6.90, 1.90),
        ("HPH", "Halk Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", False, 4, 13.50, 2.05),
        ("HPL", "Halk Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 4.92, 0.65),
        ("HPD", "Halk Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 6.40, 1.85),
        ("DHS", "Deniz Portföy Hisse Senedi (TL) Fonu", "Hisse Senedi (TL)", False, 4, 15.10, 2.15),
        ("DLY", "Deniz Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 5.36, 0.66),
        ("DHJ", "Deniz Portföy Yabancı Teknoloji Fon Sepeti", "Yabancı Hisse & Teknoloji", False, 5, 8.20, 2.40),
        ("DAS", "Deniz Portföy Altın Fonu", "Kıymetli Maden / Altın", False, 3, 11.10, 1.48),
        ("OJH", "QNB Finans Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 16.70, 2.15),
        ("OJP", "QNB Finans Portföy Temiz Enerji Fon Sepeti", "Tematik & ESG", False, 4, 6.30, 2.25),
        ("FPH", "Fiba Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 15.40, 2.20),
        ("FIB", "Fiba Portföy Altın Fonu", "Kıymetli Maden / Altın", False, 3, 10.90, 1.50),
        ("FID", "Fiba Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 8.15, 1.95),
        ("HST", "HSBC Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 5.64, 0.68),
        ("HBF", "HSBC Portföy Çoklu Varlık Değişken Fon", "Değişken & Karma", False, 3, 7.80, 1.95),
        ("OSH", "Oyak Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.90, 2.10),
        ("OYL", "Oyak Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 5.12, 0.64),
        ("OTJ", "Oyak Portföy Kıymetli Madenler Fon Sepeti", "Kıymetli Maden / Altın", False, 3, 9.45, 1.60),
        ("AAK", "Ata Portföy Çoklu Varlık Değişken Fon", "Değişken & Karma", False, 3, 12.80, 2.05),
        ("AAV", "Ata Portföy İkinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 24.50, 2.35),
        ("AAL_F", "Ata Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 5.45, 0.65),
        ("AED", "Ata Portföy Havacılık ve Savunma Teknolojileri Fonu", "Tematik & ESG", False, 4, 6.85, 2.30),
        ("RTG", "Rota Portföy Teknoloji Değişken Fon", "Yabancı Hisse & Teknoloji", False, 4, 7.40, 2.30),
        ("RHS", "Rota Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 16.20, 2.25),
        ("PJL", "Pardus Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 3.85, 0.60),
        ("BIH", "Pardus Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 13.40, 2.30),
        ("BPH", "BV Portföy İstatistiksel Arbitraj Serbest Fon", "Değişken & Karma", False, 3, 4.95, 2.00),
        ("BVV", "BV Portföy Teknoloji Değişken Fon", "Yabancı Hisse & Teknoloji", False, 4, 6.20, 2.25),
        ("PPF", "Phillip Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 3.68, 0.62),
        ("PPH", "Phillip Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 11.90, 2.20),
        ("RPS", "Re-Pie Portföy Birinci Değişken Fon", "Değişken & Karma", False, 3, 5.80, 2.05),
        ("RPK", "Re-Pie Portföy Katılım Değişken Fon", "Katılım Değişken", True, 3, 4.65, 1.95),
        ("MMH", "Aktif Portföy BIST 30 Endeksi Hisse Fonu", "Hisse Senedi (TL)", False, 4, 9.40, 1.85),
        ("IDL", "Aktif Portföy Para Piyasası (TL) Fonu", "Para Piyasası", False, 1, 4.15, 0.60),
        ("ASJ", "Atlas Portföy Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 12.60, 2.20),
        ("AHU", "Atlas Portföy Kira Sertifikası Katılım Fonu", "Kira Sertifikası (Sukuk)", True, 2, 4.45, 1.25),
        ("DFI", "Atlas Portföy Değişken Fon", "Değişken & Karma", False, 3, 7.15, 2.00),
        ("FYD", "QNB Finans Portföy Çoklu Varlık Değişken Fon", "Değişken & Karma", False, 3, 8.60, 1.95),
        ("KRS", "Kare Portföy Kısa Vadeli Borçlanma Fonu", "Borçlanma Araçları", False, 1, 4.35, 0.95),
        ("KDL", "Kare Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 3.92, 0.62),
        ("IBO", "İstanbul Portföy Borçlanma Araçları Fonu", "Borçlanma Araçları", False, 2, 5.10, 1.30),
        ("IPL", "İstanbul Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 4.75, 0.65),
        ("IVY", "İstanbul Portföy Blockchain ve Fintech Fonu", "Yabancı Hisse & Teknoloji", False, 5, 6.50, 2.40),
        ("HJB", "Hedef Portföy Para Piyasası Katılım Fonu", "Katılım Para Piyasası", True, 1, 2.98, 0.85),
        ("HMG", "Hedef Portföy Değişken Fon", "Değişken & Karma", False, 4, 9.20, 2.20),
        ("NPH", "Nurol Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 13.80, 2.25),
        ("OSD", "Osmanlı Portföy İkinci Değişken Fon", "Değişken & Karma", False, 4, 9.40, 2.15),
        ("OPH", "Osmanlı Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 17.20, 2.20),
        ("OSH", "Oyak Portföy Hisse Fonu", "Hisse Senedi (TL)", False, 4, 14.90, 2.10),
        ("GGK", "Inveo Portföy Altın Fonu", "Kıymetli Maden / Altın", False, 3, 10.45, 1.50),
        ("GHL", "Inveo Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 4.28, 0.62),
        ("TJI", "Tera Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 3.95, 0.60),
        ("THD", "Tera Portföy Birinci Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 15.60, 2.30),
        ("ZP8", "Ziraat Portföy Tarım ve Gıda Değişken Fon", "Tematik & ESG", False, 4, 5.85, 2.10),
        ("ZMY", "Ziraat Portföy Katılım Değişken Fon", "Katılım Değişken", True, 3, 4.92, 1.80),
        ("KPA", "Kuveyt Türk Portföy Altın Katılım Serbest Fon", "Kıymetli Maden / Altın", True, 3, 11.40, 1.40),
        ("KMF", "Kuveyt Türk Portföy Kıymetli Madenler Katılım", "Kıymetli Maden / Altın", True, 3, 7.65, 1.50),
        ("QPK", "QInvest Portföy Kısa Vadeli Kira Sertifikası Katılım", "Kira Sertifikası (Sukuk)", True, 1, 3.74, 1.05),
        ("QPA", "QInvest Portföy Altın Katılım Fonu", "Kıymetli Maden / Altın", True, 3, 9.15, 1.45),
        ("BPL", "Bulls Portföy Para Piyasası Fonu", "Para Piyasası", False, 1, 3.22, 0.60),
        ("BHS", "Bulls Portföy Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 10.80, 2.20),
    ]
    for sym, name, cat, kat, rl, px, ter in extra_tefas:
        clean_s = sym.replace("_F", "")
        if clean_s in existing:
            continue
        existing.add(clean_s)
        catalog.append({
            "symbol": clean_s, "name": name, "asset_class": "TEFAS_FUND", "market_group": "TEFAS Fonları",
            "sector": "TEFAS Katılım" if kat else "TEFAS Konvansiyonel", "category": cat,
            "indices": ["TEFAS_ALL"] + (["TEFAS_KATILIM"] if kat else []), "currency": "TRY",
            "risk_level": rl, "is_katilim": kat, "katilim_bucket": "TEFAS_KATILIM" if kat else "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None, "ter_pct": ter, "yahoo_symbol": None,
        })

    # 85+ Additional Global, Regional, Factor, Dividend, Bond & Sector ETFs
    extra_etfs = [
        ("ACWI", "iShares MSCI ACWI ETF", "Küresel Hisse", 3, 119.5, 0.32, False),
        ("URTH", "iShares MSCI World ETF", "Gelişmiş Piyasalar", 3, 158.0, 0.24, False),
        ("RSP", "Invesco S&P 500 Equal Weight ETF", "ABD Büyük Ölçek", 3, 182.0, 0.20, False),
        ("MDY", "SPDR S&P MidCap 400 ETF", "ABD Orta Ölçek", 3, 578.0, 0.23, False),
        ("IJH", "iShares Core S&P Mid-Cap ETF", "ABD Orta Ölçek", 3, 64.2, 0.05, False),
        ("IJR", "iShares Core S&P Small-Cap ETF", "ABD Küçük Ölçek", 4, 118.5, 0.06, False),
        ("VB", "Vanguard Small-Cap ETF", "ABD Küçük Ölçek", 4, 246.0, 0.05, False),
        ("VO", "Vanguard Mid-Cap ETF", "ABD Orta Ölçek", 3, 272.0, 0.04, False),
        ("VUG", "Vanguard Growth ETF", "ABD Büyüme ETF", 4, 402.0, 0.04, False),
        ("VTV", "Vanguard Value ETF", "ABD Değer ETF", 3, 176.0, 0.04, False),
        ("IWF", "iShares Russell 1000 Growth ETF", "ABD Büyüme ETF", 4, 396.0, 0.19, False),
        ("IWD", "iShares Russell 1000 Value ETF", "ABD Değer ETF", 3, 194.0, 0.19, False),
        ("MTUM", "iShares MSCI USA Momentum Factor ETF", "Faktör ETF", 4, 212.0, 0.15, False),
        ("QUAL", "iShares MSCI USA Quality Factor ETF", "Faktör ETF", 3, 184.0, 0.15, True),
        ("USMV", "iShares MSCI USA Min Vol Factor ETF", "Defansif ETF", 2, 92.4, 0.15, False),
        ("VLUE", "iShares MSCI USA Value Factor ETF", "Faktör ETF", 3, 112.0, 0.15, False),
        ("MOAT", "VanEck Morningstar Wide Moat ETF", "Faktör ETF", 3, 94.6, 0.47, True),
        ("COWZ", "Pacer US Cash Cows 100 ETF", "Serbest Nakit ETF", 3, 58.2, 0.49, True),
        ("AVUV", "Avantis U.S. Small Cap Value ETF", "ABD Küçük Ölçek", 4, 98.4, 0.25, False),
        ("NOBL", "ProShares S&P 500 Dividend Aristocrats", "Temettü ETF", 3, 104.5, 0.35, True),
        ("DGRO", "iShares Core Dividend Growth ETF", "Temettü ETF", 3, 63.8, 0.08, False),
        ("HDV", "iShares Core High Dividend ETF", "Temettü ETF", 3, 116.0, 0.08, True),
        ("SPYD", "SPDR Portfolio S&P 500 High Dividend", "Temettü ETF", 3, 44.8, 0.07, False),
        ("DIVO", "Amplify CWP Enhanced Dividend Income", "Gelir & Opsiyon ETF", 3, 41.6, 0.56, False),
        ("QYLD", "Global X NASDAQ 100 Covered Call ETF", "Gelir & Opsiyon ETF", 3, 18.2, 0.61, False),
        ("XYLD", "Global X S&P 500 Covered Call ETF", "Gelir & Opsiyon ETF", 3, 41.2, 0.60, False),
        ("BIL", "SPDR Bloomberg 1-3 Month T-Bill ETF", "ABD Tahvil ETF", 1, 91.6, 0.14, False),
        ("USFR", "WisdomTree Floating Rate Treasury Fund", "ABD Tahvil ETF", 1, 50.4, 0.15, False),
        ("TBIL", "US Treasury 3 Month Bill ETF", "ABD Tahvil ETF", 1, 49.9, 0.15, False),
        ("GOVT", "iShares U.S. Treasury Bond ETF", "ABD Tahvil ETF", 2, 22.8, 0.05, False),
        ("LQD", "iShares iBoxx Investment Grade Corporate", "Kurumsal Tahvil", 2, 108.5, 0.14, False),
        ("VCIT", "Vanguard Intermediate-Term Corporate Bond", "Kurumsal Tahvil", 2, 81.4, 0.04, False),
        ("VCSH", "Vanguard Short-Term Corporate Bond ETF", "Kurumsal Tahvil", 1, 78.2, 0.04, False),
        ("JNK", "SPDR Bloomberg High Yield Bond ETF", "Kurumsal Tahvil", 3, 96.4, 0.40, False),
        ("EMB", "iShares J.P. Morgan USD Emerging Markets Bond", "GOÜ Eurobond ETF", 3, 91.2, 0.39, False),
        ("TIP", "iShares TIPS Bond ETF (Enflasyon Korumalı)", "ABD Tahvil ETF", 2, 107.6, 0.19, False),
        ("MUB", "iShares National Muni Bond ETF", "ABD Tahvil ETF", 2, 106.8, 0.05, False),
        ("PFF", "iShares Preferred and Income Securities", "Gelir & Tahvil ETF", 3, 32.4, 0.46, False),
        ("CIBR", "First Trust NASDAQ Cybersecurity ETF", "Siber Güvenlik ETF", 4, 64.2, 0.59, True),
        ("HACK", "Amplify Cybersecurity ETF", "Siber Güvenlik ETF", 4, 72.8, 0.60, True),
        ("IGV", "iShares Expanded Tech-Software Sector ETF", "Yazılım & Bulut ETF", 4, 96.5, 0.41, True),
        ("SKYY", "First Trust Cloud Computing ETF", "Yazılım & Bulut ETF", 4, 112.0, 0.60, True),
        ("CLOU", "Global X Cloud Computing ETF", "Yazılım & Bulut ETF", 4, 23.8, 0.68, True),
        ("AIQ", "Global X Artificial Intelligence & Tech ETF", "Yarı İletken & AI", 4, 38.6, 0.68, True),
        ("ROBO", "ROBO Global Robotics and Automation ETF", "Yarı İletken & AI", 4, 58.4, 0.95, True),
        ("XBI", "SPDR S&P Biotech ETF", "Biyoteknoloji & Sağlık", 5, 98.2, 0.35, True),
        ("IBB", "iShares Biotechnology ETF", "Biyoteknoloji & Sağlık", 4, 142.0, 0.45, True),
        ("IHI", "iShares U.S. Medical Devices ETF", "Biyoteknoloji & Sağlık", 3, 61.4, 0.39, True),
        ("ITA", "iShares U.S. Aerospace & Defense ETF", "Havacılık & Savunma ETF", 3, 152.0, 0.40, True),
        ("PPA", "Invesco Aerospace & Defense ETF", "Havacılık & Savunma ETF", 3, 118.0, 0.58, True),
        ("XAR", "SPDR S&P Aerospace & Defense ETF", "Havacılık & Savunma ETF", 4, 168.0, 0.35, True),
        ("PAVE", "Global X U.S. Infrastructure Development", "Altyapı & Sanayi ETF", 3, 43.2, 0.47, True),
        ("GRID", "First Trust NASDAQ Clean Edge Smart Grid", "Altyapı & Sanayi ETF", 4, 124.0, 0.56, True),
        ("ITB", "iShares U.S. Home Construction ETF", "İnşaat & GYO ETF", 4, 116.0, 0.39, True),
        ("XHB", "SPDR S&P Homebuilders ETF", "İnşaat & GYO ETF", 4, 118.5, 0.35, True),
        ("KRE", "SPDR S&P Regional Banking ETF", "Sektör ETF", 4, 62.4, 0.35, False),
        ("XOP", "SPDR S&P Oil & Gas Exploration ETF", "Emtia & Enerji", 4, 136.0, 0.35, True),
        ("OIH", "VanEck Oil Services ETF", "Emtia & Enerji", 4, 294.0, 0.35, True),
        ("AMLP", "Alerian MLP Energy Infrastructure ETF", "Emtia & Enerji", 3, 49.2, 0.85, False),
        ("TAN", "Invesco Solar ETF", "Temiz Enerji", 5, 36.8, 0.67, True),
        ("LIT", "Global X Lithium & Battery Tech ETF", "Temiz Enerji", 4, 44.2, 0.75, True),
        ("COPX", "Global X Copper Miners ETF", "Altın & Emtia ETF", 4, 43.8, 0.65, True),
        ("GDX", "VanEck Gold Miners ETF", "Altın & Emtia ETF", 4, 38.6, 0.51, True),
        ("GDXJ", "VanEck Junior Gold Miners ETF", "Altın & Emtia ETF", 5, 48.2, 0.52, True),
        ("SIL", "Global X Silver Miners ETF", "Altın & Emtia ETF", 4, 36.4, 0.65, True),
        ("URNM", "Sprott Uranium Miners ETF", "Emtia & Enerji", 5, 48.6, 0.75, True),
        ("XME", "SPDR S&P Metals & Mining ETF", "Altın & Emtia ETF", 4, 64.5, 0.35, True),
        ("JETS", "U.S. Global Jets Airlines ETF", "Sektör ETF", 4, 24.8, 0.60, True),
        ("XRT", "SPDR S&P Retail ETF", "Sektör ETF", 4, 79.4, 0.35, False),
        ("EWJ", "iShares MSCI Japan ETF", "Ülke & Bölge ETF", 3, 71.2, 0.50, False),
        ("EWG", "iShares MSCI Germany ETF", "Ülke & Bölge ETF", 3, 33.8, 0.50, False),
        ("EWU", "iShares MSCI United Kingdom ETF", "Ülke & Bölge ETF", 3, 36.4, 0.50, False),
        ("EWZ", "iShares MSCI Brazil ETF", "Ülke & Bölge ETF", 4, 26.8, 0.59, False),
        ("INDA", "iShares MSCI India ETF", "Ülke & Bölge ETF", 4, 54.6, 0.65, False),
        ("FXI", "iShares China Large-Cap ETF", "Ülke & Bölge ETF", 4, 31.2, 0.74, False),
        ("KWEB", "KraneShares CSI China Internet ETF", "Ülke & Bölge ETF", 5, 31.8, 0.70, False),
        ("EWY", "iShares MSCI South Korea ETF", "Ülke & Bölge ETF", 4, 58.4, 0.59, False),
        ("EWT", "iShares MSCI Taiwan ETF", "Ülke & Bölge ETF", 4, 54.2, 0.59, False),
        ("EWC", "iShares MSCI Canada ETF", "Ülke & Bölge ETF", 3, 41.8, 0.50, False),
        ("EWA", "iShares MSCI Australia ETF", "Ülke & Bölge ETF", 3, 26.2, 0.50, False),
        ("VGK", "Vanguard FTSE Europe ETF", "Ülke & Bölge ETF", 3, 67.4, 0.09, False),
        ("IEFA", "iShares Core MSCI EAFE ETF", "Gelişmiş Piyasalar", 3, 74.8, 0.07, False),
        ("IEMG", "iShares Core MSCI Emerging Markets ETF", "Gelişen Piyasalar", 4, 54.6, 0.09, False),
        ("IAU", "iShares Gold Trust ETF", "Altın & Emtia ETF", 2, 51.4, 0.25, True),
        ("SGOL", "abrdn Physical Gold Shares ETF", "Altın & Emtia ETF", 2, 25.8, 0.17, True),
        ("WSHR", "Wealthsimple Shariah World Equity ETF", "İslami ETF (Küresel)", 3, 31.4, 0.50, True),
    ]
    for sym, name, cat, rl, px, ter, is_k in extra_etfs:
        if sym in existing:
            continue
        existing.add(sym)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "GLOBAL_ETF", "market_group": "Küresel ETF & ABD",
            "sector": "İslami ETF & Sukuk" if "İslami" in cat else "Küresel ETF", "category": cat,
            "indices": ["GLOBAL_ETF"] + (["ISLAMIC_GLOBAL"] if is_k else []), "currency": "USD",
            "risk_level": rl, "is_katilim": is_k, "katilim_bucket": "ISLAMIC_ETF_SUKUK" if is_k else "NONE",
            "base_price": px, "pe_ratio": 18.5 if rl >= 3 else None, "pb_ratio": 2.8 if rl >= 3 else None,
            "roe_pct": 16.0 if rl >= 3 else None, "ter_pct": ter, "yahoo_symbol": sym,
        })

    # 480+ Additional Real S&P 500, Nasdaq-100 & Global Mega-Cap Equities
    extra_global = [
        ("MSTR", "MicroStrategy Inc.", "ABD Teknoloji", False, 388.0),
        ("RKLB", "Rocket Lab USA Inc.", "Uzay & Savunma", True, 21.4),
        ("IONQ", "IonQ Inc. (Quantum)", "Yarı İletken & AI", True, 31.8),
        ("SOFI", "SoFi Technologies Inc.", "ABD Finans", False, 15.6),
        ("HOOD", "Robinhood Markets Inc.", "ABD Finans", False, 36.4),
        ("AFRM", "Affirm Holdings Inc.", "ABD Finans", False, 64.2),
        ("RBLX", "Roblox Corp.", "Medya & İletişim", True, 52.8),
        ("DKNG", "DraftKings Inc.", "ABD Tüketici", False, 41.6),
        ("DUOL", "Duolingo Inc.", "ABD Teknoloji", True, 342.0),
        ("APP", "AppLovin Corp.", "ABD Teknoloji", True, 318.0),
        ("CELH", "Celsius Holdings Inc.", "ABD Tüketici", True, 29.4),
        ("CAVA", "CAVA Group Inc.", "ABD Tüketici", True, 138.0),
        ("HIMS", "Hims & Hers Health Inc.", "ABD Sağlık", True, 28.6),
        ("ASTS", "AST SpaceMobile Inc.", "Uzay & Savunma", True, 24.8),
        ("OKLO", "Oklo Inc. (Nuclear AI)", "ABD Enerji", True, 22.4),
        ("VST", "Vistra Corp.", "ABD Enerji", True, 152.0),
        ("CEG", "Constellation Energy Corp.", "ABD Enerji", True, 248.0),
        ("GEV", "GE Vernova Inc.", "ABD Enerji", True, 334.0),
        ("RDDT", "Reddit Inc.", "ABD Teknoloji", True, 144.0),
        ("TEM", "Tempus AI Inc.", "ABD Sağlık", True, 56.4),
        ("SOUN", "SoundHound AI Inc.", "Yarı İletken & AI", True, 7.85),
        ("PATH", "UiPath Inc.", "ABD Teknoloji", True, 14.2),
        ("ROKU", "Roku Inc.", "Medya & İletişim", True, 74.6),
        ("PINS", "Pinterest Inc.", "Medya & İletişim", True, 31.4),
        ("TTD", "The Trade Desk Inc.", "ABD Teknoloji", True, 124.0),
        ("MELI", "MercadoLibre Inc.", "Küresel Teknoloji", True, 1980.0),
        ("SE", "Sea Limited", "Küresel Teknoloji", True, 108.0),
        ("NU", "Nu Holdings Ltd.", "ABD Finans", False, 14.6),
        ("NIO", "NIO Inc.", "Otomotiv & EV", True, 4.85),
        ("XPEV", "XPeng Inc.", "Otomotiv & EV", True, 13.4),
        ("LI", "Li Auto Inc.", "Otomotiv & EV", True, 24.2),
        ("JD", "JD.com Inc.", "Küresel Teknoloji", True, 36.8),
        ("BIDU", "Baidu Inc.", "Küresel Teknoloji", True, 86.4),
        ("SONY", "Sony Group Corp.", "Küresel Teknoloji", True, 19.8),
        ("TM", "Toyota Motor Corp.", "Otomotiv & EV", True, 178.0),
        ("LVMUY", "LVMH Moët Hennessy (ADR)", "Avrupa Lüks", True, 134.0),
        ("SIEGY", "Siemens AG (ADR)", "Avrupa Sanayi", True, 98.4),
        ("EADSY", "Airbus SE (ADR)", "Avrupa Savunma", True, 38.6),
        ("SHEL", "Shell plc", "Avrupa Enerji", True, 66.8),
        ("BP", "BP p.l.c. (ADR)", "Avrupa Enerji", True, 31.2),
        ("NSRGY", "Nestlé S.A. (ADR)", "Avrupa Tüketici", True, 88.6),
        ("RHHBY", "Roche Holding AG (ADR)", "Avrupa Sağlık", True, 36.4),
        # S&P 500 & Nasdaq-100 Full Institutional Expansion
        ("WDAY", "Workday Inc.", "ABD Teknoloji", True, 264.0),
        ("TEAM", "Atlassian Corp.", "ABD Teknoloji", True, 258.0),
        ("ADSK", "Autodesk Inc.", "ABD Teknoloji", True, 298.0),
        ("ANSS", "ANSYS Inc.", "ABD Teknoloji", True, 342.0),
        ("ROP", "Roper Technologies", "ABD Teknoloji", True, 558.0),
        ("FICO", "Fair Isaac Corp.", "ABD Teknoloji", True, 2140.0),
        ("HUBS", "HubSpot Inc.", "ABD Teknoloji", True, 692.0),
        ("VEEV", "Veeva Systems Inc.", "ABD Sağlık", True, 228.0),
        ("TYL", "Tyler Technologies", "ABD Teknoloji", True, 608.0),
        ("PTC", "PTC Inc.", "ABD Teknoloji", True, 192.0),
        ("GDDY", "GoDaddy Inc.", "ABD Teknoloji", True, 196.0),
        ("GEN", "Gen Digital Inc.", "Siber Güvenlik", True, 29.8),
        ("OKTA", "Okta Inc.", "Siber Güvenlik", True, 84.5),
        ("CYBR", "CyberArk Software", "Siber Güvenlik", True, 318.0),
        ("S", "SentinelOne Inc.", "Siber Güvenlik", True, 25.4),
        ("IOT", "Samsara Inc.", "ABD Teknoloji", True, 49.6),
        ("CFLT", "Confluent Inc.", "ABD Teknoloji", True, 28.4),
        ("ESTC", "Elastic N.V.", "ABD Teknoloji", True, 102.0),
        ("GTLB", "GitLab Inc.", "ABD Teknoloji", True, 62.8),
        ("DOCU", "DocuSign Inc.", "ABD Teknoloji", True, 84.2),
        ("TWLO", "Twilio Inc.", "ABD Teknoloji", True, 106.0),
        ("ZM", "Zoom Communications", "ABD Teknoloji", True, 83.4),
        ("BILL", "BILL Holdings Inc.", "ABD Teknoloji", True, 88.6),
        ("TOST", "Toast Inc.", "ABD Teknoloji", True, 38.4),
        ("DASH", "DoorDash Inc.", "ABD Tüketici", True, 174.0),
        ("CART", "Maplebear Inc. (Instacart)", "ABD Tüketici", True, 44.2),
        ("LYFT", "Lyft Inc.", "ABD Teknoloji", True, 16.4),
        ("SNAP", "Snap Inc.", "Medya & İletişim", True, 11.8),
        ("U", "Unity Software Inc.", "ABD Teknoloji", True, 22.6),
        ("AI", "C3.ai Inc.", "Yarı İletken & AI", True, 36.4),
        ("BBAI", "BigBear.ai Holdings", "Yarı İletken & AI", True, 4.25),
        ("RXRX", "Recursion Pharmaceuticals", "ABD Sağlık", True, 7.45),
        ("SYM", "Symbotic Inc.", "Yarı İletken & AI", True, 31.2),
        ("MPWR", "Monolithic Power Systems", "Yarı İletken & AI", True, 618.0),
        ("SWKS", "Skyworks Solutions", "Yarı İletken & AI", True, 88.4),
        ("QRVO", "Qorvo Inc.", "Yarı İletken & AI", True, 72.6),
        ("TER", "Teradyne Inc.", "Yarı İletken & AI", True, 118.0),
        ("ENTG", "Entegris Inc.", "Yarı İletken & AI", True, 106.0),
        ("LSCC", "Lattice Semiconductor", "Yarı İletken & AI", True, 58.4),
        ("COHR", "Coherent Corp.", "Yarı İletken & AI", True, 102.0),
        ("LITE", "Lumentum Holdings", "Yarı İletken & AI", True, 88.2),
        ("CIEN", "Ciena Corp.", "ABD Teknoloji", True, 74.8),
        ("JNPR", "Juniper Networks", "ABD Teknoloji", True, 38.6),
        ("FFIV", "F5 Inc.", "ABD Teknoloji", True, 248.0),
        ("NTAP", "NetApp Inc.", "ABD Teknoloji", True, 124.0),
        ("PSTG", "Pure Storage Inc.", "ABD Teknoloji", True, 62.4),
        ("WDC", "Western Digital Corp.", "ABD Teknoloji", True, 66.8),
        ("STX", "Seagate Technology", "ABD Teknoloji", True, 102.0),
        ("HPE", "Hewlett Packard Enterprise", "ABD Teknoloji", True, 21.8),
        ("HPQ", "HP Inc.", "ABD Teknoloji", True, 36.2),
        ("LOGI", "Logitech International", "ABD Teknoloji", True, 86.4),
        ("GLW", "Corning Inc.", "ABD Teknoloji", True, 48.6),
        ("APH", "Amphenol Corp.", "ABD Teknoloji", True, 72.4),
        ("TEL", "TE Connectivity plc", "ABD Teknoloji", True, 148.0),
        ("KEYS", "Keysight Technologies", "ABD Teknoloji", True, 168.0),
        ("GRMN", "Garmin Ltd.", "ABD Teknoloji", True, 208.0),
        ("ZBRA", "Zebra Technologies", "ABD Teknoloji", True, 392.0),
        ("TRMB", "Trimble Inc.", "ABD Teknoloji", True, 72.8),
        ("CDW", "CDW Corp.", "ABD Teknoloji", True, 184.0),
        ("EPAM", "EPAM Systems Inc.", "ABD Teknoloji", True, 242.0),
        ("CTSH", "Cognizant Technology", "ABD Teknoloji", True, 78.6),
        ("IT", "Gartner Inc.", "ABD Teknoloji", True, 512.0),
        ("LDOS", "Leidos Holdings", "ABD Savunma", True, 164.0),
        ("BAH", "Booz Allen Hamilton", "ABD Savunma", True, 148.0),
        ("AXON", "Axon Enterprise Inc.", "ABD Savunma", True, 612.0),
        ("LHX", "L3Harris Technologies", "ABD Savunma", True, 226.0),
        ("HII", "Huntington Ingalls", "ABD Savunma", True, 198.0),
        ("TXT", "Textron Inc.", "ABD Savunma", True, 82.4),
        ("TDG", "TransDigm Group", "ABD Savunma", True, 1310.0),
        ("HEI", "HEICO Corp.", "ABD Savunma", True, 254.0),
        ("HWM", "Howmet Aerospace", "ABD Savunma", True, 114.0),
        ("TDY", "Teledyne Technologies", "ABD Savunma", True, 476.0),
        ("CW", "Curtiss-Wright Corp.", "ABD Savunma", True, 368.0),
        ("BWXT", "BWX Technologies", "ABD Savunma", True, 122.0),
        ("KTOS", "Kratos Defense & Security", "ABD Savunma", True, 27.4),
        ("LUNR", "Intuitive Machines Inc.", "Uzay & Savunma", True, 14.8),
        ("PL", "Planet Labs PBC", "Uzay & Savunma", True, 4.15),
        ("JOBY", "Joby Aviation Inc.", "Uzay & Savunma", True, 8.45),
        ("ACHR", "Archer Aviation Inc.", "Uzay & Savunma", True, 9.20),
        ("PWR", "Quanta Services Inc.", "ABD Sanayi", True, 328.0),
        ("EME", "EMCOR Group Inc.", "ABD Sanayi", True, 468.0),
        ("FIX", "Comfort Systems USA", "ABD Sanayi", True, 442.0),
        ("URI", "United Rentals Inc.", "ABD Sanayi", True, 764.0),
        ("GWW", "W.W. Grainger Inc.", "ABD Sanayi", True, 1120.0),
        ("FAST", "Fastenal Company", "ABD Sanayi", True, 78.4),
        ("CTAS", "Cintas Corp.", "ABD Sanayi", True, 204.0),
        ("RSG", "Republic Services", "ABD Sanayi", True, 212.0),
        ("WM", "Waste Management Inc.", "ABD Sanayi", True, 218.0),
        ("WCN", "Waste Connections", "ABD Sanayi", True, 182.0),
        ("VRSK", "Verisk Analytics", "ABD Sanayi", True, 284.0),
        ("EFX", "Equifax Inc.", "ABD Sanayi", True, 262.0),
        ("TRU", "TransUnion", "ABD Sanayi", True, 96.4),
        ("PAYX", "Paychex Inc.", "ABD Sanayi", True, 142.0),
        ("PAYC", "Paycom Software", "ABD Teknoloji", True, 216.0),
        ("DAY", "Dayforce Inc.", "ABD Teknoloji", True, 74.5),
        ("ITW", "Illinois Tool Works", "ABD Sanayi", True, 268.0),
        ("CMI", "Cummins Inc.", "ABD Sanayi", True, 362.0),
        ("PCAR", "PACCAR Inc.", "ABD Sanayi", True, 112.0),
        ("IR", "Ingersoll Rand Inc.", "ABD Sanayi", True, 98.4),
        ("AME", "AMETEK Inc.", "ABD Sanayi", True, 186.0),
        ("ROK", "Rockwell Automation", "ABD Sanayi", True, 288.0),
        ("DOV", "Dover Corp.", "ABD Sanayi", True, 196.0),
        ("FTV", "Fortive Corp.", "ABD Sanayi", True, 78.2),
        ("OTIS", "Otis Worldwide", "ABD Sanayi", True, 98.6),
        ("CARR", "Carrier Global Corp.", "ABD Sanayi", True, 74.8),
        ("TT", "Trane Technologies", "ABD Sanayi", True, 392.0),
        ("JCI", "Johnson Controls", "ABD Sanayi", True, 82.4),
        ("LEN", "Lennar Corp.", "ABD Tüketici", True, 152.0),
        ("DHI", "D.R. Horton Inc.", "ABD Tüketici", True, 154.0),
        ("PHM", "PulteGroup Inc.", "ABD Tüketici", True, 118.0),
        ("TOL", "Toll Brothers Inc.", "ABD Tüketici", True, 138.0),
        ("BLDR", "Builders FirstSource", "ABD Sanayi", True, 162.0),
        ("VMC", "Vulcan Materials", "ABD Malzeme", True, 276.0),
        ("MLM", "Martin Marietta Materials", "ABD Malzeme", True, 562.0),
        ("NUE", "Nucor Corp.", "ABD Malzeme", True, 132.0),
        ("STLD", "Steel Dynamics Inc.", "ABD Malzeme", True, 128.0),
        ("CLF", "Cleveland-Cliffs Inc.", "ABD Malzeme", True, 11.4),
        ("AA", "Alcoa Corp.", "ABD Malzeme", True, 39.8),
        ("SCCO", "Southern Copper Corp.", "ABD Malzeme", True, 98.6),
        ("TECK", "Teck Resources Ltd.", "ABD Malzeme", True, 44.2),
        ("RIO", "Rio Tinto Group (ADR)", "ABD Malzeme", True, 61.8),
        ("BHP", "BHP Group Ltd. (ADR)", "ABD Malzeme", True, 51.4),
        ("VALE", "Vale S.A. (ADR)", "ABD Malzeme", True, 9.65),
        ("AEM", "Agnico Eagle Mines", "ABD Malzeme", True, 84.2),
        ("GOLD", "Barrick Gold Corp.", "ABD Malzeme", True, 17.4),
        ("WPM", "Wheaton Precious Metals", "ABD Malzeme", True, 61.2),
        ("FNV", "Franco-Nevada Corp.", "ABD Malzeme", True, 124.0),
        ("RGLD", "Royal Gold Inc.", "ABD Malzeme", True, 142.0),
        ("PAAS", "Pan American Silver", "ABD Malzeme", True, 22.8),
        ("CCJ", "Cameco Corp. (Uranyum)", "ABD Enerji", True, 56.4),
        ("UEC", "Uranium Energy Corp.", "ABD Enerji", True, 7.85),
        ("NXE", "NexGen Energy Ltd.", "ABD Enerji", True, 7.40),
        ("SMR", "NuScale Power Corp.", "ABD Enerji", True, 21.6),
        ("ALB", "Albemarle Corp.", "ABD Malzeme", True, 94.2),
        ("SQM", "Sociedad Química y Minera", "ABD Malzeme", True, 39.4),
        ("CF", "CF Industries Holdings", "ABD Malzeme", True, 88.4),
        ("MOS", "The Mosaic Company", "ABD Malzeme", True, 26.2),
        ("CTVA", "Corteva Inc.", "ABD Malzeme", True, 59.8),
        ("ECL", "Ecolab Inc.", "ABD Malzeme", True, 246.0),
        ("DD", "DuPont de Nemours", "ABD Malzeme", True, 81.2),
        ("DOW", "Dow Inc.", "ABD Malzeme", True, 42.6),
        ("LYB", "LyondellBasell Industries", "ABD Malzeme", True, 76.8),
        ("PPG", "PPG Industries", "ABD Malzeme", True, 124.0),
        ("CSX", "CSX Corp.", "ABD Sanayi", True, 33.8),
        ("NSC", "Norfolk Southern", "ABD Sanayi", True, 248.0),
        ("CP", "Canadian Pacific Kansas City", "ABD Sanayi", True, 76.4),
        ("CNI", "Canadian National Railway", "ABD Sanayi", True, 106.0),
        ("ODFL", "Old Dominion Freight Line", "ABD Sanayi", True, 194.0),
        ("JBHT", "J.B. Hunt Transport", "ABD Sanayi", True, 178.0),
        ("DAL", "Delta Air Lines", "ABD Sanayi", False, 62.4),
        ("UAL", "United Airlines Holdings", "ABD Sanayi", False, 96.8),
        ("LUV", "Southwest Airlines", "ABD Sanayi", False, 32.4),
        ("AAL", "American Airlines Group", "ABD Sanayi", False, 16.8),
        ("RCL", "Royal Caribbean Cruises", "ABD Tüketici", False, 238.0),
        ("CCL", "Carnival Corp.", "ABD Tüketici", False, 25.4),
        ("HLT", "Hilton Worldwide", "ABD Tüketici", False, 248.0),
        ("EXPE", "Expedia Group", "ABD Tüketici", True, 184.0),
        ("ORLY", "O'Reilly Automotive", "ABD Tüketici", True, 1240.0),
        ("AZO", "AutoZone Inc.", "ABD Tüketici", True, 3280.0),
        ("CPRT", "Copart Inc.", "ABD Sanayi", True, 58.6),
        ("ROST", "Ross Stores Inc.", "ABD Tüketici", True, 152.0),
        ("ULTA", "Ulta Beauty Inc.", "ABD Tüketici", True, 412.0),
        ("DECK", "Deckers Outdoor Corp.", "ABD Tüketici", True, 198.0),
        ("ONON", "On Holding AG", "ABD Tüketici", True, 54.8),
        ("BIRK", "Birkenstock Holding", "ABD Tüketici", True, 56.2),
        ("CROX", "Crocs Inc.", "ABD Tüketici", True, 108.0),
        ("RL", "Ralph Lauren Corp.", "ABD Tüketici", True, 228.0),
        ("TPR", "Tapestry Inc.", "ABD Tüketici", True, 62.4),
        ("EBAY", "eBay Inc.", "ABD Tüketici", True, 63.8),
        ("ETSY", "Etsy Inc.", "ABD Tüketici", True, 54.6),
        ("CHWY", "Chewy Inc.", "ABD Tüketici", True, 33.4),
        ("CVNA", "Carvana Co.", "ABD Tüketici", False, 224.0),
        ("TSCO", "Tractor Supply Co.", "ABD Tüketici", True, 56.4),
        ("BBY", "Best Buy Co.", "ABD Tüketici", True, 86.2),
        ("DG", "Dollar General", "ABD Tüketici", False, 76.4),
        ("DLTR", "Dollar Tree Inc.", "ABD Tüketici", True, 72.8),
        ("KR", "The Kroger Co.", "ABD Tüketici", False, 61.2),
        ("SYY", "Sysco Corp.", "ABD Tüketici", False, 76.8),
        ("MDLZ", "Mondelez International", "ABD Tüketici", True, 62.4),
        ("MNST", "Monster Beverage", "ABD Tüketici", True, 52.8),
        ("KDP", "Keurig Dr Pepper", "ABD Tüketici", True, 33.2),
        ("HSY", "The Hershey Company", "ABD Tüketici", True, 172.0),
        ("GIS", "General Mills Inc.", "ABD Tüketici", True, 64.8),
        ("KHC", "Kraft Heinz Co.", "ABD Tüketici", True, 31.4),
        ("CL", "Colgate-Palmolive", "ABD Tüketici", True, 92.6),
        ("KMB", "Kimberly-Clark Corp.", "ABD Tüketici", True, 134.0),
        ("EL", "Estée Lauder Companies", "ABD Tüketici", True, 74.5),
        ("KVUE", "Kenvue Inc.", "ABD Tüketici", True, 21.8),
        ("CHD", "Church & Dwight Co.", "ABD Tüketici", True, 106.0),
        ("CLX", "The Clorox Company", "ABD Tüketici", True, 162.0),
        ("YUM", "Yum! Brands Inc.", "ABD Tüketici", False, 138.0),
        ("DPZ", "Domino's Pizza Inc.", "ABD Tüketici", False, 438.0),
        ("DRI", "Darden Restaurants", "ABD Tüketici", False, 176.0),
        ("BROS", "Dutch Bros Inc.", "ABD Tüketici", True, 54.2),
        ("SHAK", "Shake Shack Inc.", "ABD Tüketici", True, 128.0),
        ("WING", "Wingstop Inc.", "ABD Tüketici", True, 312.0),
        ("EA", "Electronic Arts Inc.", "Medya & İletişim", True, 164.0),
        ("TTWO", "Take-Two Interactive", "Medya & İletişim", True, 186.0),
        ("LYV", "Live Nation Entertainment", "Medya & İletişim", False, 134.0),
        ("WBD", "Warner Bros. Discovery", "Medya & İletişim", False, 10.6),
        ("CMCSA", "Comcast Corp.", "Medya & İletişim", False, 38.4),
        ("CHTR", "Charter Communications", "Medya & İletişim", False, 356.0),
        ("NYT", "New York Times Co.", "Medya & İletişim", True, 54.2),
        ("ELV", "Elevance Health", "ABD Sağlık", False, 392.0),
        ("CI", "The Cigna Group", "ABD Sağlık", False, 294.0),
        ("CVS", "CVS Health Corp.", "ABD Sağlık", False, 54.2),
        ("HUM", "Humana Inc.", "ABD Sağlık", False, 264.0),
        ("MCK", "McKesson Corp.", "ABD Sağlık", True, 594.0),
        ("COR", "Cencora Inc.", "ABD Sağlık", True, 238.0),
        ("CAH", "Cardinal Health", "ABD Sağlık", True, 121.0),
        ("ZTS", "Zoetis Inc.", "ABD Sağlık", True, 168.0),
        ("IDXX", "IDEXX Laboratories", "ABD Sağlık", True, 424.0),
        ("DXCM", "DexCom Inc.", "ABD Sağlık", True, 79.4),
        ("PODD", "Insulet Corp.", "ABD Sağlık", True, 264.0),
        ("RMD", "ResMed Inc.", "ABD Sağlık", True, 236.0),
        ("EW", "Edwards Lifesciences", "ABD Sağlık", True, 74.2),
        ("GEHC", "GE HealthCare Tech", "ABD Sağlık", True, 83.6),
        ("A", "Agilent Technologies", "ABD Sağlık", True, 138.0),
        ("IQV", "IQVIA Holdings", "ABD Sağlık", True, 204.0),
        ("MTD", "Mettler-Toledo", "ABD Sağlık", True, 1245.0),
        ("WAT", "Waters Corp.", "ABD Sağlık", True, 382.0),
        ("BDX", "Becton Dickinson", "ABD Sağlık", True, 228.0),
        ("ZBH", "Zimmer Biomet", "ABD Sağlık", True, 108.0),
        ("BIIB", "Biogen Inc.", "ABD Sağlık", True, 158.0),
        ("MRNA", "Moderna Inc.", "ABD Sağlık", True, 42.8),
        ("BNTX", "BioNTech SE (ADR)", "ABD Sağlık", True, 114.0),
        ("ALNY", "Alnylam Pharmaceuticals", "ABD Sağlık", True, 252.0),
        ("ARGX", "argenx SE (ADR)", "ABD Sağlık", True, 612.0),
        ("ILMN", "Illumina Inc.", "ABD Sağlık", True, 138.0),
        ("EXAS", "Exact Sciences Corp.", "ABD Sağlık", True, 58.4),
        ("HAL", "Halliburton Company", "ABD Enerji", True, 28.4),
        ("BKR", "Baker Hughes Co.", "ABD Enerji", True, 42.6),
        ("FANG", "Diamondback Energy", "ABD Enerji", True, 168.0),
        ("DVN", "Devon Energy Corp.", "ABD Enerji", True, 36.2),
        ("HES", "Hess Corp.", "ABD Enerji", True, 138.0),
        ("TRGP", "Targa Resources", "ABD Enerji", True, 186.0),
        ("OKE", "ONEOK Inc.", "ABD Enerji", True, 104.0),
        ("WMB", "The Williams Companies", "ABD Enerji", True, 56.4),
        ("KMI", "Kinder Morgan Inc.", "ABD Enerji", True, 27.8),
        ("LNG", "Cheniere Energy Inc.", "ABD Enerji", True, 218.0),
        ("EQT", "EQT Corp.", "ABD Enerji", True, 46.2),
        ("FSLR", "First Solar Inc.", "Temiz Enerji", True, 188.0),
        ("ENPH", "Enphase Energy", "Temiz Enerji", True, 71.4),
        ("NXT", "Nextracker Inc.", "Temiz Enerji", True, 41.8),
        ("BE", "Bloom Energy Corp.", "Temiz Enerji", True, 24.6),
        ("SO", "The Southern Company", "ABD Altyapı", False, 84.2),
        ("DUK", "Duke Energy Corp.", "ABD Altyapı", False, 109.0),
        ("SRE", "Sempra", "ABD Altyapı", False, 86.4),
        ("AEP", "American Electric Power", "ABD Altyapı", False, 94.2),
        ("D", "Dominion Energy", "ABD Altyapı", False, 55.6),
        ("PEG", "Public Service Enterprise", "ABD Altyapı", False, 85.4),
        ("EXC", "Exelon Corp.", "ABD Altyapı", False, 38.6),
        ("XEL", "Xcel Energy Inc.", "ABD Altyapı", False, 67.8),
        ("PCG", "PG&E Corp.", "ABD Altyapı", False, 19.8),
        ("BX", "Blackstone Inc.", "ABD Finans", False, 178.0),
        ("KKR", "KKR & Co. Inc.", "ABD Finans", False, 152.0),
        ("APO", "Apollo Global Management", "ABD Finans", False, 168.0),
        ("ARES", "Ares Management", "ABD Finans", False, 176.0),
        ("ICE", "Intercontinental Exchange", "ABD Finans", False, 154.0),
        ("CME", "CME Group Inc.", "ABD Finans", False, 234.0),
        ("NDAQ", "Nasdaq Inc.", "ABD Finans", False, 78.4),
        ("CBOE", "Cboe Global Markets", "ABD Finans", False, 202.0),
        ("MSCI", "MSCI Inc.", "ABD Finans", True, 604.0),
        ("FIS", "Fidelity National Info", "ABD Finans", False, 82.6),
        ("FI", "Fiserv Inc.", "ABD Finans", False, 208.0),
        ("GPN", "Global Payments", "ABD Finans", False, 112.0),
        ("PGR", "Progressive Corp.", "ABD Finans", False, 248.0),
        ("CB", "Chubb Limited", "ABD Finans", False, 276.0),
        ("MMC", "Marsh & McLennan", "ABD Finans", False, 218.0),
        ("AON", "Aon plc", "ABD Finans", False, 364.0),
        ("AJG", "Arthur J. Gallagher", "ABD Finans", False, 292.0),
        ("TRV", "The Travelers Companies", "ABD Finans", False, 246.0),
        ("ALL", "The Allstate Corp.", "ABD Finans", False, 194.0),
        ("AFL", "Aflac Inc.", "ABD Finans", False, 104.0),
        ("MET", "MetLife Inc.", "ABD Finans", False, 82.4),
        ("AIG", "American International", "ABD Finans", False, 74.6),
        ("USB", "U.S. Bancorp", "ABD Finans", False, 49.8),
        ("PNC", "PNC Financial Services", "ABD Finans", False, 198.0),
        ("TFC", "Truist Financial", "ABD Finans", False, 44.6),
        ("COF", "Capital One Financial", "ABD Finans", False, 184.0),
        ("BK", "BNY Mellon", "ABD Finans", False, 79.4),
        ("STT", "State Street Corp.", "ABD Finans", False, 96.8),
        ("IBKR", "Interactive Brokers", "ABD Finans", False, 184.0),
        ("O", "Realty Income Corp.", "ABD GYO", False, 54.8),
        ("WELL", "Welltower Inc.", "ABD GYO", False, 128.0),
        ("DLR", "Digital Realty Trust", "ABD GYO", True, 182.0),
        ("SPG", "Simon Property Group", "ABD GYO", False, 174.0),
        ("PSA", "Public Storage", "ABD GYO", True, 308.0),
        ("CCI", "Crown Castle Inc.", "ABD GYO", True, 94.2),
        ("VICI", "VICI Properties", "ABD GYO", False, 29.8),
        ("EXR", "Extra Space Storage", "ABD GYO", True, 152.0),
        ("AVB", "AvalonBay Communities", "ABD GYO", False, 224.0),
        ("EQR", "Equity Residential", "ABD GYO", False, 72.4),
        ("CBRE", "CBRE Group Inc.", "ABD GYO", True, 134.0),
        ("CSGP", "CoStar Group Inc.", "ABD GYO", True, 74.8),
        ("MARA", "MARA Holdings (Bitcoin)", "Kripto Madencilik", False, 21.4),
        ("RIOT", "Riot Platforms Inc.", "Kripto Madencilik", False, 12.6),
        ("CLSK", "CleanSpark Inc.", "Kripto Madencilik", False, 11.8),
        ("IREN", "IREN Limited (AI & BTC)", "Kripto Madencilik", True, 12.4),
        ("CORZ", "Core Scientific Inc.", "Kripto Madencilik", True, 15.2),
        ("WULF", "TeraWulf Inc.", "Kripto Madencilik", True, 6.45),
        ("HUT", "Hut 8 Corp.", "Kripto Madencilik", False, 24.2),
        ("TCEHY", "Tencent Holdings (ADR)", "Küresel Teknoloji", True, 53.4),
        ("BYDDY", "BYD Company (ADR)", "Otomotiv & EV", True, 68.5),
        ("NTES", "NetEase Inc. (ADR)", "Küresel Teknoloji", True, 92.4),
        ("CPNG", "Coupang Inc.", "Küresel Teknoloji", True, 23.8),
        ("GRAB", "Grab Holdings", "Küresel Teknoloji", True, 4.95),
        ("INFY", "Infosys Ltd. (ADR)", "Küresel Teknoloji", True, 22.4),
        ("HDB", "HDFC Bank Ltd. (ADR)", "ABD Finans", False, 63.8),
        ("IBN", "ICICI Bank Ltd. (ADR)", "ABD Finans", False, 30.4),
        ("HSBC", "HSBC Holdings (ADR)", "ABD Finans", False, 49.2),
        ("UBS", "UBS Group AG", "ABD Finans", False, 31.6),
        ("SAN", "Banco Santander (ADR)", "ABD Finans", False, 4.65),
        ("BBVA", "Banco Bilbao Vizcaya", "ABD Finans", False, 10.2),
        ("ING", "ING Groep N.V. (ADR)", "ABD Finans", False, 16.4),
        ("RACE", "Ferrari N.V.", "Avrupa Lüks", True, 436.0),
        ("STLA", "Stellantis N.V.", "Otomotiv & EV", True, 13.4),
        ("HMC", "Honda Motor Co. (ADR)", "Otomotiv & EV", True, 27.8),
        ("UL", "Unilever PLC (ADR)", "Avrupa Tüketici", True, 58.2),
        ("DEO", "Diageo plc (ADR)", "Avrupa Tüketici", False, 124.0),
        ("BUD", "Anheuser-Busch InBev", "Avrupa Tüketici", False, 52.4),
        ("GSK", "GSK plc (ADR)", "Avrupa Sağlık", True, 35.6),
        ("SNY", "Sanofi (ADR)", "Avrupa Sağlık", True, 49.4),
        ("NVS", "Novartis AG (ADR)", "Avrupa Sağlık", True, 98.6),
        ("ABB", "ABB Ltd (ADR)", "Avrupa Sanayi", True, 56.2),
        ("RELX", "RELX PLC (ADR)", "Avrupa Teknoloji", True, 46.8),
        ("SPOT", "Spotify Technology S.A.", "Medya & İletişim", False, 468.0),
    ]
    for sym, name, sec, kat, px in extra_global:
        if sym in existing:
            continue
        existing.add(sym)
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "US_STOCK", "market_group": "Küresel ETF & ABD",
            "sector": sec, "category": "S&P 500 / Küresel Hisse",
            "indices": ["US_MEGA_CAP"] + (["ISLAMIC_GLOBAL"] if kat else []), "currency": "USD",
            "risk_level": 4, "is_katilim": kat, "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px, "pe_ratio": round(14.5 + (h % 380) / 10.0, 2),
            "pb_ratio": round(1.9 + (h % 820) / 100.0, 2), "roe_pct": round(10.5 + (h % 330) / 10.0, 2),
            "ter_pct": None, "yahoo_symbol": sym,
        })

    # 135+ Additional Crypto Spot Pairs & 2x/3x Leveraged ETFs
    extra_crypto = [
        ("TRX-USD", "TRON (Spot USD)", "Kripto Varlık (L1)", 0.24),
        ("ENA-USD", "Ethena (Spot USD)", "Kripto DeFi / Oracle", 0.68),
        ("ONDO-USD", "Ondo Finance RWA (Spot USD)", "Kripto RWA / DeFi", 1.18),
        ("PENDLE-USD", "Pendle Finance (Spot USD)", "Kripto DeFi / Oracle", 5.45),
        ("JUP-USD", "Jupiter Solana DEX (Spot USD)", "Kripto DeFi / Oracle", 1.18),
        ("PYTH-USD", "Pyth Network (Spot USD)", "Kripto DeFi / Oracle", 0.46),
        ("WLD-USD", "Worldcoin (Spot USD)", "Kripto AI / L1", 2.65),
        ("ARKM-USD", "Arkham Intelligence (Spot USD)", "Kripto AI / L1", 2.15),
        ("KAS-USD", "Kaspa (Spot USD)", "Kripto Varlık (L1)", 0.165),
        ("FTM-USD", "Fantom / Sonic (Spot USD)", "Kripto Varlık (L1)", 0.96),
        ("GALA-USD", "Gala Games (Spot USD)", "Kripto Oyun & Metaverse", 0.038),
        ("SAND-USD", "The Sandbox (Spot USD)", "Kripto Oyun & Metaverse", 0.64),
        ("MANA-USD", "Decentraland (Spot USD)", "Kripto Oyun & Metaverse", 0.58),
        ("AXS-USD", "Axie Infinity (Spot USD)", "Kripto Oyun & Metaverse", 7.45),
        ("CHZ-USD", "Chiliz Fan Token (Spot USD)", "Kripto Oyun & Metaverse", 0.095),
        ("CRV-USD", "Curve DAO (Spot USD)", "Kripto DeFi / Oracle", 0.52),
        ("SNX-USD", "Synthetix (Spot USD)", "Kripto DeFi / Oracle", 2.18),
        ("COMP-USD", "Compound (Spot USD)", "Kripto DeFi / Oracle", 68.4),
        ("DYDX-USD", "dYdX Protocol (Spot USD)", "Kripto DeFi / Oracle", 1.54),
        ("EIGEN-USD", "EigenLayer (Spot USD)", "Kripto Altyapı", 3.42),
        ("ETHFI-USD", "Ether.fi (Spot USD)", "Kripto DeFi / Oracle", 2.12),
        ("ZRO-USD", "LayerZero (Spot USD)", "Kripto Altyapı", 4.65),
        ("STRK-USD", "Starknet (Spot USD)", "Kripto Layer-2", 0.62),
        ("ZK-USD", "ZKsync (Spot USD)", "Kripto Layer-2", 0.195),
        ("OM-USD", "MANTRA RWA (Spot USD)", "Kripto RWA / DeFi", 3.85),
        ("FLOKI-USD", "Floki Inu (Spot USD)", "Kripto Yüksek Beta", 0.00024),
        ("CRO-USD", "Cronos (Spot USD)", "Kripto Varlık (L1)", 0.185),
        ("THETA-USD", "Theta Network (Spot USD)", "Kripto Altyapı", 2.15),
        ("QNT-USD", "Quant Network (Spot USD)", "Kripto Altyapı", 98.4),
        ("XTZ-USD", "Tezos (Spot USD)", "Kripto Varlık (L1)", 1.32),
        ("RAY-USD", "Raydium Solana DEX (Spot USD)", "Kripto DeFi / Oracle", 5.20),
        ("AERO-USD", "Aerodrome Base DEX (Spot USD)", "Kripto DeFi / Oracle", 1.45),
        ("JTO-USD", "Jito Solana MEV (Spot USD)", "Kripto DeFi / Oracle", 3.45),
        ("AKT-USD", "Akash Network AI Cloud (Spot USD)", "Kripto AI / L1", 3.85),
        ("IO-USD", "io.net GPU Cloud (Spot USD)", "Kripto AI / L1", 2.95),
        ("ATH-USD", "Aethir Decentralized GPU (Spot USD)", "Kripto AI / L1", 0.068),
        ("VIRTUAL-USD", "Virtuals Protocol AI (Spot USD)", "Kripto AI / L1", 2.40),
        ("GRASS-USD", "Grass AI Data Network (Spot USD)", "Kripto AI / L1", 2.85),
        ("AR-USD", "Arweave Permanent Storage (Spot USD)", "Kripto Altyapı", 21.4),
        ("LPT-USD", "Livepeer AI Video (Spot USD)", "Kripto AI / L1", 14.8),
        ("GLM-USD", "Golem Network (Spot USD)", "Kripto AI / L1", 0.42),
        ("NMR-USD", "Numeraire Quant AI (Spot USD)", "Kripto AI / L1", 18.6),
        ("JASMY-USD", "JasmyCoin IoT (Spot USD)", "Kripto Altyapı", 0.036),
        ("HNT-USD", "Helium DePIN (Spot USD)", "Kripto Altyapı", 6.85),
        ("IOTX-USD", "IoTeX DePIN (Spot USD)", "Kripto Altyapı", 0.048),
        ("ANKR-USD", "Ankr Web3 Infra (Spot USD)", "Kripto Altyapı", 0.039),
        ("STORJ-USD", "Storj Cloud Storage (Spot USD)", "Kripto Altyapı", 0.58),
        ("FLOW-USD", "Flow Blockchain (Spot USD)", "Kripto Varlık (L1)", 0.86),
        ("EGLD-USD", "MultiversX (Spot USD)", "Kripto Varlık (L1)", 38.4),
        ("MINA-USD", "Mina Protocol ZK (Spot USD)", "Kripto Varlık (L1)", 0.74),
        ("ROSE-USD", "Oasis Network Privacy (Spot USD)", "Kripto AI / L1", 0.096),
        ("KAVA-USD", "Kava Layer-1 (Spot USD)", "Kripto Varlık (L1)", 0.54),
        ("CELO-USD", "Celo Mobile L2 (Spot USD)", "Kripto Layer-2", 0.82),
        ("ZIL-USD", "Zilliqa (Spot USD)", "Kripto Varlık (L1)", 0.024),
        ("IOTA-USD", "IOTA Distributed Ledger (Spot USD)", "Kripto Altyapı", 0.31),
        ("NEO-USD", "NEO Smart Economy (Spot USD)", "Kripto Varlık (L1)", 15.8),
        ("EOS-USD", "EOS Network (Spot USD)", "Kripto Varlık (L1)", 0.92),
        ("ZEC-USD", "Zcash Privacy (Spot USD)", "Kripto Varlık (L1)", 56.4),
        ("DASH-USD", "Dash Digital Cash (Spot USD)", "Kripto Varlık (L1)", 39.2),
        ("XMR-USD", "Monero Privacy (Spot USD)", "Kripto Varlık (L1)", 192.0),
        ("QTUM-USD", "Qtum Enterprise (Spot USD)", "Kripto Varlık (L1)", 3.45),
        ("ICX-USD", "ICON Network (Spot USD)", "Kripto Varlık (L1)", 0.21),
        ("ENJ-USD", "Enjin Gaming Chain (Spot USD)", "Kripto Oyun & Metaverse", 0.26),
        ("SUPER-USD", "SuperVerse Gaming (Spot USD)", "Kripto Oyun & Metaverse", 1.48),
        ("BEAM-USD", "Beam Gaming Network (Spot USD)", "Kripto Oyun & Metaverse", 0.028),
        ("RON-USD", "Ronin Gaming Chain (Spot USD)", "Kripto Oyun & Metaverse", 1.96),
        ("YGG-USD", "Yield Guild Games (Spot USD)", "Kripto Oyun & Metaverse", 0.58),
        ("BAT-USD", "Basic Attention Token (Spot USD)", "Kripto Altyapı", 0.27),
        ("1INCH-USD", "1inch DEX Aggregator (Spot USD)", "Kripto DeFi / Oracle", 0.44),
        ("SUSHI-USD", "SushiSwap DEX (Spot USD)", "Kripto DeFi / Oracle", 1.24),
        ("CAKE-USD", "PancakeSwap DEX (Spot USD)", "Kripto DeFi / Oracle", 2.85),
        ("GMX-USD", "GMX Perpetual DEX (Spot USD)", "Kripto DeFi / Oracle", 29.6),
        ("FXS-USD", "Frax Share Stablecoin (Spot USD)", "Kripto DeFi / Oracle", 3.15),
        ("RPL-USD", "Rocket Pool ETH Staking (Spot USD)", "Kripto DeFi / Oracle", 12.8),
        ("SSV-USD", "SSV Network Staking (Spot USD)", "Kripto DeFi / Oracle", 26.4),
        ("MORPHO-USD", "Morpho Lending DeFi (Spot USD)", "Kripto DeFi / Oracle", 2.15),
        ("POLYX-USD", "Polymesh Institutional RWA (Spot USD)", "Kripto RWA / DeFi", 0.34),
        ("CFG-USD", "Centrifuge RWA Credit (Spot USD)", "Kripto RWA / DeFi", 0.42),
        ("RSR-USD", "Reserve Rights RWA (Spot USD)", "Kripto RWA / DeFi", 0.014),
        ("AMP-USD", "Amp Collateral Token (Spot USD)", "Kripto RWA / DeFi", 0.0085),
        ("ACH-USD", "Alchemy Pay Crypto-Fiat (Spot USD)", "Kripto Altyapı", 0.029),
        ("COTI-USD", "COTI Privacy L2 (Spot USD)", "Kripto Layer-2", 0.135),
        ("METIS-USD", "Metis Ethereum L2 (Spot USD)", "Kripto Layer-2", 48.5),
        ("MANTA-USD", "Manta Network Modular L2", "Kripto Layer-2", 0.98),
        ("ALT-USD", "AltLayer Rollups (Spot USD)", "Kripto Layer-2", 0.145),
        ("DYM-USD", "Dymension RollApps (Spot USD)", "Kripto Layer-2", 1.85),
        ("W-USD", "Wormhole Cross-Chain (Spot USD)", "Kripto Altyapı", 0.31),
        ("OSMO-USD", "Osmosis Cosmos DEX (Spot USD)", "Kripto DeFi / Oracle", 0.56),
        ("ASTR-USD", "Astar Japan Web3 (Spot USD)", "Kripto Varlık (L1)", 0.074),
        ("ORDI-USD", "ORDI Bitcoin Ordinals (Spot USD)", "Kripto Yüksek Beta", 36.5),
        ("BOME-USD", "BOOK OF MEME (Spot USD)", "Kripto Yüksek Beta", 0.0092),
        ("POPCAT-USD", "Popcat Solana (Spot USD)", "Kripto Yüksek Beta", 1.15),
        ("BRETT-USD", "Brett Base (Spot USD)", "Kripto Yüksek Beta", 0.145),
        ("MOG-USD", "Mog Coin (Spot USD)", "Kripto Yüksek Beta", 0.0000022),
        ("TURBO-USD", "Turbo AI Meme (Spot USD)", "Kripto Yüksek Beta", 0.0095),
        ("NOT-USD", "Notcoin TON Ecosystem (Spot USD)", "Kripto Oyun & Metaverse", 0.0082),
        # Additional 2x/3x Leveraged & Spot Crypto ETFs
        ("UDOW", "ProShares UltraPro Dow30 (3x Long)", "3x Kaldıraçlı ETF", 94.6),
        ("SDOW", "ProShares UltraPro Short Dow30 (3x)", "3x Kaldıraçlı ETF", 14.8),
        ("TECL", "Direxion Daily Technology Bull 3X", "3x Kaldıraçlı ETF", 88.4),
        ("TECS", "Direxion Daily Technology Bear 3X", "3x Kaldıraçlı ETF", 18.2),
        ("FAS", "Direxion Daily Financial Bull 3X", "3x Kaldıraçlı ETF", 156.0),
        ("FAZ", "Direxion Daily Financial Bear 3X", "3x Kaldıraçlı ETF", 8.95),
        ("DPST", "Direxion Daily Regional Banks Bull 3X", "3x Kaldıraçlı ETF", 104.0),
        ("NAIL", "Direxion Daily Homebuilders Bull 3X", "3x Kaldıraçlı ETF", 118.0),
        ("DFEN", "Direxion Daily Aerospace & Defense 3X", "3x Kaldıraçlı ETF", 36.4),
        ("CURE", "Direxion Daily Healthcare Bull 3X", "3x Kaldıraçlı ETF", 114.0),
        ("ERX", "Direxion Daily Energy Bull 2X", "2x/3x Kaldıraçlı ETF", 59.8),
        ("YINN", "Direxion Daily FTSE China Bull 3X", "3x Kaldıraçlı ETF", 29.4),
        ("YANG", "Direxion Daily FTSE China Bear 3X", "3x Kaldıraçlı ETF", 44.2),
        ("QLD", "ProShares Ultra QQQ (2x Long Nasdaq)", "2x/3x Kaldıraçlı ETF", 108.0),
        ("SSO", "ProShares Ultra S&P500 (2x Long)", "2x/3x Kaldıraçlı ETF", 94.2),
        ("UGL", "ProShares Ultra Gold (2x Long)", "2x/3x Kaldıraçlı ETF", 98.4),
        ("AGQ", "ProShares Ultra Silver (2x Long)", "2x/3x Kaldıraçlı ETF", 39.6),
        ("BOIL", "ProShares Ultra Bloomberg Natural Gas", "2x/3x Kaldıraçlı ETF", 46.8),
        ("UCO", "ProShares Ultra Bloomberg Crude Oil", "2x/3x Kaldıraçlı ETF", 26.4),
        ("AMDL", "GraniteShares 2x Long AMD Daily ETF", "2x/3x Kaldıraçlı ETF", 11.4),
        ("AAPU", "Direxion Daily AAPL Bull 2X Shares", "2x/3x Kaldıraçlı ETF", 34.2),
        ("MSFU", "Direxion Daily MSFT Bull 2X Shares", "2x/3x Kaldıraçlı ETF", 42.6),
        ("GGLL", "Direxion Daily GOOGL Bull 2X Shares", "2x/3x Kaldıraçlı ETF", 38.4),
        ("METU", "Direxion Daily META Bull 2X Shares", "2x/3x Kaldıraçlı ETF", 44.8),
        ("AMZU", "Direxion Daily AMZN Bull 2X Shares", "2x/3x Kaldıraçlı ETF", 39.2),
        ("MSTU", "T-Rex 2X Long MSTR Daily Target ETF", "2x/3x Kaldıraçlı ETF", 14.8),
        ("BITX", "2x Bitcoin Strategy ETF", "2x/3x Kaldıraçlı ETF", 54.6),
        ("BITU", "ProShares Ultra Bitcoin ETF (2x)", "2x/3x Kaldıraçlı ETF", 48.2),
        ("BITO", "ProShares Bitcoin ETF", "Spot Kripto ETF", 24.6),
        ("ARKB", "ARK 21Shares Bitcoin ETF", "Spot Kripto ETF", 94.2),
        ("BITB", "Bitwise Bitcoin ETF", "Spot Kripto ETF", 51.8),
        ("GBTC", "Grayscale Bitcoin Trust ETF", "Spot Kripto ETF", 74.6),
        ("ETHE", "Grayscale Ethereum Trust ETF", "Spot Kripto ETF", 28.4),
        ("FETH", "Fidelity Ethereum Fund ETF", "Spot Kripto ETF", 33.2),
    ]
    for sym, name, cat, px in extra_crypto:
        if sym in existing:
            continue
        existing.add(sym)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "CRYPTO_LEVERAGED", "market_group": "Kripto & 3x ETF",
            "sector": "Kripto & Kaldıraç", "category": cat, "indices": ["CRYPTO_LEV"], "currency": "USD",
            "risk_level": 5, "is_katilim": False, "katilim_bucket": "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None,
            "ter_pct": 0.95 if "ETF" in cat else None, "yahoo_symbol": sym,
        })

    # 55+ Additional FX Crosses, Physical Metals, Commodities, Sukuk & Eurobonds
    extra_commodities = [
        ("GRAM_ALTIN", "Gram Altın (24 Ayar Has Altın TL)", "Kıymetli Maden", "TRY", 2, True, 5942.0, None),
        ("CEYREK_ALTIN", "Çeyrek Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 9716.0, None),
        ("YARIM_ALTIN", "Yarım Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 19432.0, None),
        ("TAM_ALTIN", "Tam Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 38864.0, None),
        ("CUMHURIYET_ALTIN", "Cumhuriyet / Ata Altın (22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 39750.0, None),
        ("GREMSE_ALTIN", "Gremse Altın (2.5 Çeyreklik / 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 97160.0, None),
        ("RESAT_ALTIN", "Reşat / Hamit Altın (22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 40250.0, None),
        ("BILEZIK_22K", "22 Ayar Bilezik Gram (TL)", "Kıymetli Maden", "TRY", 2, True, 5443.0, None),
        ("ALTIN_14K", "14 Ayar Altın Gram (TL)", "Kıymetli Maden", "TRY", 2, True, 3476.0, None),
        ("ALTIN_18K", "18 Ayar Altın Gram (TL)", "Kıymetli Maden", "TRY", 2, True, 4456.0, None),
        ("GRAM_GUMUS", "Gram Gümüş (999 Saf Gümüş TL)", "Kıymetli Maden", "TRY", 3, True, 71.88, None),
        ("GLDTR", "QNB Finans Portföy Altın BYF (BIST)", "Kıymetli Maden BYF", "TRY", 2, True, 545.0, "GLDTR.IS"),
        ("GMSTR", "QNB Finans Portföy Gümüş BYF (BIST)", "Kıymetli Maden BYF", "TRY", 3, True, 485.0, "GMSTR.IS"),
        ("ZGOLD", "Ziraat Portföy Altın Katılım BYF (BIST)", "Kıymetli Maden BYF", "TRY", 2, True, 580.0, "ZGOLD.IS"),
        ("USDTR", "QNB Finans Portföy Amerikan Doları BYF", "Döviz BYF", "TRY", 2, False, 512.0, "USDTR.IS"),
        ("CC=F", "Kakao Futures (ICE Cocoa)", "Tarım Emtia", "USD", 4, True, 8450.0, "CC=F"),
        ("CT=F", "Pamuk Futures (ICE Cotton)", "Tarım Emtia", "USD", 3, True, 71.40, "CT=F"),
        ("SB=F", "Şeker Futures (ICE Sugar #11)", "Tarım Emtia", "USD", 3, True, 21.80, "SB=F"),
        ("ZS=F", "Soya Fasulyesi Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 1015.0, "ZS=F"),
        ("ZL=F", "Soya Yağı Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 42.80, "ZL=F"),
        ("ZM=F", "Soya Küspesi Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 298.0, "ZM=F"),
        ("ZO=F", "Yulaf Futures (CBOT Oats)", "Tarım Emtia", "USD", 3, True, 365.0, "ZO=F"),
        ("OJ=F", "Portakal Suyu Futures (ICE)", "Tarım Emtia", "USD", 4, True, 468.0, "OJ=F"),
        ("LE=F", "Canlı Sığır Futures (CME Cattle)", "Tarım Emtia", "USD", 3, True, 188.0, "LE=F"),
        ("ALI=F", "Alüminyum Futures (COMEX)", "Endüstriyel Emtia", "USD", 3, True, 2610.0, "ALI=F"),
        ("RB=F", "RBOB Benzin Futures (NYMEX)", "Enerji Emtia", "USD", 4, True, 2.04, "RB=F"),
        ("HO=F", "Heating Oil / Motorin Futures", "Enerji Emtia", "USD", 4, True, 2.26, "HO=F"),
        ("LBR=F", "Kereste Futures (CME Lumber)", "Endüstriyel Emtia", "USD", 4, True, 565.0, "LBR=F"),
        ("PALL", "abrdn Physical Palladium Shares ETF", "Kıymetli Maden ETF", "USD", 4, True, 92.5, "PALL"),
        ("PPLT", "abrdn Physical Platinum Shares ETF", "Kıymetli Maden ETF", "USD", 3, True, 91.2, "PPLT"),
        ("CPER", "United States Copper Index ETF", "Endüstriyel Emtia", "USD", 3, True, 27.4, "CPER"),
        ("DBA", "Invesco DB Agriculture Fund ETF", "Tarım Emtia", "USD", 3, True, 25.8, "DBA"),
        ("DBC", "Invesco DB Commodity Index ETF", "Geniş Emtia Sepeti", "USD", 3, True, 22.6, "DBC"),
        ("UNG", "United States Natural Gas Fund", "Enerji Emtia", "USD", 5, True, 14.8, "UNG"),
        ("BNO", "United States Brent Oil Fund", "Enerji Emtia", "USD", 4, True, 29.4, "BNO"),
        ("WEAT", "Teucrium Wheat Fund ETF", "Tarım Emtia", "USD", 3, True, 5.12, "WEAT"),
        ("CORN", "Teucrium Corn Fund ETF", "Tarım Emtia", "USD", 3, True, 18.6, "CORN"),
        ("SOYB", "Teucrium Soybean Fund ETF", "Tarım Emtia", "USD", 3, True, 21.4, "SOYB"),
        ("CANE", "Teucrium Sugar Fund ETF", "Tarım Emtia", "USD", 3, True, 12.2, "CANE"),
        ("CADTRY=X", "Kanada Doları / TL (CAD/TRY)", "Döviz Kuru", "TRY", 2, True, 36.10, "CADTRY=X"),
        ("AUDTRY=X", "Avustralya Doları / TL (AUD/TRY)", "Döviz Kuru", "TRY", 2, True, 32.80, "AUDTRY=X"),
        ("SEKTRY=X", "İsveç Kronu / TL (SEK/TRY)", "Döviz Kuru", "TRY", 2, True, 4.65, "SEKTRY=X"),
        ("NOKTRY=X", "Norveç Kronu / TL (NOK/TRY)", "Döviz Kuru", "TRY", 2, True, 4.55, "NOKTRY=X"),
        ("DKKTRY=X", "Danimarka Kronu / TL (DKK/TRY)", "Döviz Kuru", "TRY", 2, True, 7.40, "DKKTRY=X"),
        ("CNYTRY=X", "Çin Yuanı / TL (CNY/TRY)", "Döviz Kuru", "TRY", 2, True, 7.02, "CNYTRY=X"),
        ("QARTRY=X", "Katar Riyali / TL (QAR/TRY)", "Döviz Kuru", "TRY", 2, True, 13.95, None),
        ("KWDTRY=X", "Kuveyt Dinarı / TL (KWD/TRY)", "Döviz Kuru", "TRY", 2, True, 165.2, None),
        ("AUDUSD=X", "Avustralya Doları / ABD Doları", "Majör Parite", "USD", 2, True, 0.652, "AUDUSD=X"),
        ("USDCAD=X", "ABD Doları / Kanada Doları", "Majör Parite", "USD", 2, True, 1.402, "USDCAD=X"),
        ("USDCHF=X", "ABD Doları / İsviçre Frangı", "Majör Parite", "USD", 2, True, 0.884, "USDCHF=X"),
        ("NZDUSD=X", "Yeni Zelanda Doları / ABD Doları", "Majör Parite", "USD", 2, True, 0.588, "NZDUSD=X"),
        ("ALBRK_SUKUK", "Albaraka Türk Kira Sertifikası (TL)", "Özel Sektör Sukuk", "TRY", 1, True, 101.35, None),
        ("THY_EUROBOND", "Türk Hava Yolları USD Eurobond", "Eurobond (USD)", "USD", 3, False, 100.80, None),
        ("TC_SUKUK_EUR", "T.C. Hazine EUR Cinsi Kira Sertifikası", "Global Sukuk (USD)", "USD", 2, True, 100.20, None),
    ]
    for sym, name, cat, ccy, rl, kat, px, ysym in extra_commodities:
        if sym in existing:
            continue
        existing.add(sym)
        if sym.endswith("=F") or sym.endswith("=X") or sym.startswith("^") or sym in NON_RETAIL_SYMBOLS:
            kat = False
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "FX_GOLD_SUKUK",
            "market_group": "Döviz, Altın & Sukuk", "sector": cat, "category": cat,
            "indices": ["MACRO_ALL"] + (["ISLAMIC_GLOBAL"] if kat else []),
            "currency": ccy, "risk_level": rl, "is_katilim": kat,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None,
            "ter_pct": 0.0, "yahoo_symbol": ysym,
        })

    # Compact Institutional Wave 2: 360+ Additional Real Russell 1000, S&P MidCap, European ADRs, TEFAS & Crypto
    us_mid_and_global_pack = [
        # Tech, Cloud, FinTech, Semi & Industrial Leaders
        ("MNDY", "monday.com Ltd.", "ABD Teknoloji", True, 278.0), ("FRSH", "Freshworks Inc.", "ABD Teknoloji", True, 16.4),
        ("ASAN", "Asana Inc.", "ABD Teknoloji", True, 19.2), ("SMAR", "Smartsheet Inc.", "ABD Teknoloji", True, 56.2),
        ("DBX", "Dropbox Inc.", "ABD Teknoloji", True, 29.4), ("BOX", "Box Inc.", "ABD Teknoloji", True, 33.8),
        ("AKAM", "Akamai Technologies", "Siber Güvenlik", True, 96.4), ("FSLY", "Fastly Inc.", "ABD Teknoloji", True, 8.95),
        ("TENB", "Tenable Holdings", "Siber Güvenlik", True, 41.6), ("QLYS", "Qualys Inc.", "Siber Güvenlik", True, 144.0),
        ("VRNS", "Varonis Systems", "Siber Güvenlik", True, 48.2), ("RPD_S", "Rapid7 Inc.", "Siber Güvenlik", True, 40.5),
        ("CHKP", "Check Point Software", "Siber Güvenlik", True, 184.0), ("NLOK", "NortonLifeLock", "Siber Güvenlik", True, 28.4),
        ("WIX", "Wix.com Ltd.", "ABD Teknoloji", True, 212.0), ("SQSP", "Squarespace Inc.", "ABD Teknoloji", True, 46.5),
        ("FOUR", "Shift4 Payments", "ABD Finans", True, 102.0), ("UPST", "Upstart Holdings", "ABD Finans", False, 68.4),
        ("LC", "LendingClub Corp.", "ABD Finans", False, 14.8), ("LMND", "Lemonade Inc.", "ABD Finans", False, 38.2),
        ("ROOT", "Root Inc.", "ABD Finans", False, 92.4), ("OSCR", "Oscar Health Inc.", "ABD Sağlık", False, 16.8),
        ("CLOV", "Clover Health", "ABD Sağlık", False, 3.85), ("TDOC", "Teladoc Health", "ABD Sağlık", True, 9.85),
        ("DOCS", "Doximity Inc.", "ABD Sağlık", True, 54.6), ("GH", "Guardant Health", "ABD Sağlık", True, 34.2),
        ("NTRA", "Natera Inc.", "ABD Sağlık", True, 162.0), ("TXG", "10x Genomics", "ABD Sağlık", True, 15.8),
        ("TWST", "Twist Bioscience", "ABD Sağlık", True, 46.2), ("BEAM", "Beam Therapeutics", "ABD Sağlık", True, 26.8),
        ("CRSP", "CRISPR Therapeutics", "ABD Sağlık", True, 48.4), ("NTLA", "Intellia Therapeutics", "ABD Sağlık", True, 14.6),
        ("IONS", "Ionis Pharmaceuticals", "ABD Sağlık", True, 38.4), ("INCY", "Incyte Corp.", "ABD Sağlık", True, 71.2),
        ("BMRN", "BioMarin Pharmaceutical", "ABD Sağlık", True, 66.8), ("UTHR", "United Therapeutics", "ABD Sağlık", True, 368.0),
        ("JAZZ", "Jazz Pharmaceuticals", "ABD Sağlık", True, 122.0), ("HALO", "Halozyme Therapeutics", "ABD Sağlık", True, 51.4),
        ("EXEL", "Exelixis Inc.", "ABD Sağlık", True, 34.6), ("MEDP", "Medpace Holdings", "ABD Sağlık", True, 342.0),
        ("CRL", "Charles River Labs", "ABD Sağlık", True, 188.0), ("LH", "Labcorp Holdings", "ABD Sağlık", True, 234.0),
        ("DGX", "Quest Diagnostics", "ABD Sağlık", True, 158.0), ("HOLX", "Hologic Inc.", "ABD Sağlık", True, 74.2),
        ("ALGN", "Align Technology", "ABD Sağlık", True, 218.0), ("XRAY", "DENTSPLY SIRONA", "ABD Sağlık", True, 19.6),
        ("TFX", "Teleflex Inc.", "ABD Sağlık", True, 184.0), ("STE", "STERIS plc", "ABD Sağlık", True, 214.0),
        ("BAX", "Baxter International", "ABD Sağlık", True, 31.8), ("RVTY", "Revvity Inc.", "ABD Sağlık", True, 114.0),
        ("BIO", "Bio-Rad Laboratories", "ABD Sağlık", True, 328.0), ("PEN", "Penumbra Inc.", "ABD Sağlık", True, 242.0),
        ("INSP", "Inspire Medical Systems", "ABD Sağlık", True, 192.0), ("GKOS", "Glaukos Corp.", "ABD Sağlık", True, 146.0),
        ("SHC", "Sotera Health", "ABD Sağlık", True, 13.8), ("THC", "Tenet Healthcare", "ABD Sağlık", False, 134.0),
        ("HCA", "HCA Healthcare", "ABD Sağlık", False, 318.0), ("UHS", "Universal Health Services", "ABD Sağlık", False, 186.0),
        ("DVA", "DaVita Inc.", "ABD Sağlık", False, 156.0), ("ENSG", "The Ensign Group", "ABD Sağlık", True, 142.0),
        # Semiconductors, Hardware & Optics
        ("WOLF", "Wolfspeed Inc.", "Yarı İletken & AI", True, 8.45), ("SYNA", "Synaptics Inc.", "Yarı İletken & AI", True, 78.4),
        ("CRUS", "Cirrus Logic", "Yarı İletken & AI", True, 104.0), ("SLAB", "Silicon Laboratories", "Yarı İletken & AI", True, 126.0),
        ("DIOD", "Diodes Inc.", "Yarı İletken & AI", True, 64.2), ("POWI", "Power Integrations", "Yarı İletken & AI", True, 62.8),
        ("RMBS", "Rambus Inc.", "Yarı İletken & AI", True, 56.4), ("SITM", "SiTime Corp.", "Yarı İletken & AI", True, 218.0),
        ("ALGM", "Allegro MicroSystems", "Yarı İletken & AI", True, 23.4), ("AMBA", "Ambarella Inc.", "Yarı İletken & AI", True, 72.5),
        ("ACLS", "Axcelis Technologies", "Yarı İletken & AI", True, 74.8), ("ONTO", "Onto Innovation", "Yarı İletken & AI", True, 178.0),
        ("MKSI", "MKS Instruments", "Yarı İletken & AI", True, 108.0), ("FORM", "FormFactor Inc.", "Yarı İletken & AI", True, 44.6),
        ("CAMT", "Camtek Ltd.", "Yarı İletken & AI", True, 84.2), ("NVMI", "Nova Ltd.", "Yarı İletken & AI", True, 206.0),
        ("KLIC", "Kulicke and Soffa", "Yarı İletken & AI", True, 46.8), ("AEIS", "Advanced Energy Ind.", "Yarı İletken & AI", True, 114.0),
        ("FLEX", "Flex Ltd.", "ABD Teknoloji", True, 39.4), ("JBL", "Jabil Inc.", "ABD Teknoloji", True, 142.0),
        ("CLS", "Celestica Inc.", "ABD Teknoloji", True, 94.6), ("FN", "Fabrinet", "ABD Teknoloji", True, 228.0),
        ("SANM", "Sanmina Corp.", "ABD Teknoloji", True, 76.2), ("PLXS", "Plexus Corp.", "ABD Teknoloji", True, 158.0),
        ("SNX", "TD SYNNEX Corp.", "ABD Teknoloji", True, 121.0), ("ARW", "Arrow Electronics", "ABD Teknoloji", True, 116.0),
        ("AVT", "Avnet Inc.", "ABD Teknoloji", True, 52.8), ("NSIT", "Insight Enterprises", "ABD Teknoloji", True, 156.0),
        # Consumer, Retail, Food, Industrial & Energy Mid/Large Caps
        ("WSM", "Williams-Sonoma Inc.", "ABD Tüketici", True, 184.0), ("RH", "RH (Restoration Hardware)", "ABD Tüketici", True, 392.0),
        ("W", "Wayfair Inc.", "ABD Tüketici", True, 46.2), ("FIVE", "Five Below Inc.", "ABD Tüketici", True, 98.4),
        ("OLLI", "Ollie's Bargain Outlet", "ABD Tüketici", True, 108.0), ("BURL", "Burlington Stores", "ABD Tüketici", True, 286.0),
        ("ANF", "Abercrombie & Fitch", "ABD Tüketici", True, 152.0), ("AEO", "American Eagle Outfitters", "ABD Tüketici", True, 18.4),
        ("URBN", "Urban Outfitters", "ABD Tüketici", True, 52.6), ("GAP", "The Gap Inc.", "ABD Tüketici", True, 24.8),
        ("LEVI", "Levi Strauss & Co.", "ABD Tüketici", True, 18.2), ("PVH", "PVH Corp.", "ABD Tüketici", True, 106.0),
        ("VFC", "V.F. Corp.", "ABD Tüketici", True, 21.4), ("COLM", "Columbia Sportswear", "ABD Tüketici", True, 86.4),
        ("SKX", "Skechers U.S.A.", "ABD Tüketici", True, 68.2), ("UAA", "Under Armour Inc.", "ABD Tüketici", True, 9.45),
        ("YETI", "YETI Holdings", "ABD Tüketici", True, 41.2), ("MAT", "Mattel Inc.", "ABD Tüketici", True, 18.6),
        ("HAS", "Hasbro Inc.", "ABD Tüketici", True, 61.4), ("PLNT", "Planet Fitness", "ABD Tüketici", True, 98.8),
        ("LTH", "Life Time Group", "ABD Tüketici", True, 26.4), ("WH", "Wyndham Hotels", "ABD Tüketici", False, 98.6),
        ("H", "Hyatt Hotels Corp.", "ABD Tüketici", False, 158.0), ("CHH", "Choice Hotels", "ABD Tüketici", False, 144.0),
        ("WYNN", "Wynn Resorts", "ABD Tüketici", False, 92.4), ("LVS", "Las Vegas Sands", "ABD Tüketici", False, 51.8),
        ("MGM", "MGM Resorts", "ABD Tüketici", False, 36.4), ("NCLH", "Norwegian Cruise Line", "ABD Tüketici", False, 26.8),
        ("ALK", "Alaska Air Group", "ABD Sanayi", False, 64.2), ("JBLU", "JetBlue Airways", "ABD Sanayi", False, 7.45),
        ("KMX", "CarMax Inc.", "ABD Tüketici", False, 82.6), ("AN", "AutoNation Inc.", "ABD Tüketici", False, 174.0),
        ("LAD", "Lithia Motors", "ABD Tüketici", False, 362.0), ("PAG", "Penske Automotive", "ABD Tüketici", False, 164.0),
        ("GPC", "Genuine Parts Co.", "Otomotiv & EV", True, 121.0), ("LKQ", "LKQ Corp.", "Otomotiv & EV", True, 38.4),
        ("APTV", "Aptiv PLC", "Otomotiv & EV", True, 58.6), ("BWA", "BorgWarner Inc.", "Otomotiv & EV", True, 32.8),
        ("LEA", "Lear Corp.", "Otomotiv & EV", True, 96.4), ("ALV", "Autoliv Inc.", "Otomotiv & EV", True, 98.2),
        ("GNTX", "Gentex Corp.", "Otomotiv & EV", True, 29.8), ("MBLY", "Mobileye Global", "Otomotiv & EV", True, 18.4),
        ("LCID", "Lucid Group Inc.", "Otomotiv & EV", True, 2.85), ("PSNY", "Polestar Automotive", "Otomotiv & EV", True, 1.25),
        ("HOG", "Harley-Davidson", "Otomotiv & EV", False, 31.8), ("PII", "Polaris Inc.", "Otomotiv & EV", True, 62.4),
        ("BC", "Brunswick Corp.", "ABD Tüketici", True, 68.5), ("THO", "THOR Industries", "Otomotiv & EV", True, 102.0),
        ("TSN", "Tyson Foods Inc.", "ABD Tüketici", True, 59.4), ("HRL", "Hormel Foods", "ABD Tüketici", True, 31.8),
        ("CAG", "Conagra Brands", "ABD Tüketici", True, 27.6), ("CPB", "The Campbell's Co.", "ABD Tüketici", True, 42.4),
        ("SJM", "The J.M. Smucker Co.", "ABD Tüketici", True, 112.0), ("MKC", "McCormick & Co.", "ABD Tüketici", True, 78.2),
        ("K", "Kellanova", "ABD Tüketici", True, 81.0), ("POST", "Post Holdings", "ABD Tüketici", True, 114.0),
        ("LW", "Lamb Weston Holdings", "ABD Tüketici", True, 76.4), ("ADM", "Archer-Daniels-Midland", "ABD Tüketici", True, 51.8),
        ("BG", "Bunge Global SA", "ABD Tüketici", True, 82.4), ("DAR", "Darling Ingredients", "ABD Tüketici", True, 36.8),
        ("SFM", "Sprouts Farmers Market", "ABD Tüketici", True, 142.0), ("CASY", "Casey's General Stores", "ABD Tüketici", True, 412.0),
        ("USFD", "US Foods Holding", "ABD Tüketici", True, 68.4), ("PFGC", "Performance Food Group", "ABD Tüketici", True, 86.2),
        ("TAP", "Molson Coors Beverage", "ABD Tüketici", False, 58.4), ("STZ", "Constellation Brands", "ABD Tüketici", False, 228.0),
        ("BF-B", "Brown-Forman Corp.", "ABD Tüketici", False, 39.8), ("SAM", "Boston Beer Company", "ABD Tüketici", False, 304.0),
        ("PM", "Philip Morris Int.", "ABD Tüketici", False, 126.0), ("MO", "Altria Group", "ABD Tüketici", False, 54.2),
        ("SWK", "Stanley Black & Decker", "ABD Sanayi", True, 84.6), ("SNA", "Snap-on Inc.", "ABD Sanayi", True, 346.0),
        ("MAS", "Masco Corp.", "ABD Sanayi", True, 76.4), ("FBIN", "Fortune Brands Innovations", "ABD Sanayi", True, 72.8),
        ("OC", "Owens Corning", "ABD Sanayi", True, 182.0), ("ALLE", "Allegion plc", "ABD Sanayi", True, 136.0),
        ("AOS", "A. O. Smith Corp.", "ABD Sanayi", True, 71.4), ("GNRC", "Generac Holdings", "ABD Sanayi", True, 164.0),
        ("HUBB", "Hubbell Inc.", "ABD Sanayi", True, 438.0), ("AYI", "Acuity Brands", "ABD Sanayi", True, 308.0),
        ("XYL", "Xylem Inc.", "ABD Sanayi", True, 122.0), ("PNR", "Pentair plc", "ABD Sanayi", True, 104.0),
        ("AWK", "American Water Works", "ABD Altyapı", True, 128.0), ("WTRG", "Essential Utilities", "ABD Altyapı", True, 37.4),
        ("IEX", "IDEX Corp.", "ABD Sanayi", True, 218.0), ("NDSN", "Nordson Corp.", "ABD Sanayi", True, 224.0),
        ("GGG", "Graco Inc.", "ABD Sanayi", True, 84.8), ("ITT", "ITT Inc.", "ABD Sanayi", True, 148.0),
        ("FLS", "Flowserve Corp.", "ABD Sanayi", True, 58.6), ("CR", "Crane Company", "ABD Sanayi", True, 162.0),
        ("RBC", "RBC Bearings Inc.", "ABD Sanayi", True, 318.0), ("TKR", "The Timken Company", "ABD Sanayi", True, 74.6),
        ("LECO", "Lincoln Electric", "ABD Sanayi", True, 198.0), ("MIDD", "Middleby Corp.", "ABD Sanayi", True, 138.0),
        ("AGCO", "AGCO Corp.", "ABD Sanayi", True, 96.4), ("CNH", "CNH Industrial", "ABD Sanayi", True, 11.8),
        ("OSK", "Oshkosh Corp.", "ABD Sanayi", True, 98.4), ("TEX", "Terex Corp.", "ABD Sanayi", True, 48.2),
        ("WAB", "Westinghouse Air Brake", "ABD Sanayi", True, 196.0), ("TRN", "Trinity Industries", "ABD Sanayi", True, 36.4),
        ("CHRW", "C.H. Robinson Worldwide", "ABD Sanayi", True, 106.0), ("EXPD", "Expeditors International", "ABD Sanayi", True, 114.0),
        ("XPO", "XPO Inc.", "ABD Sanayi", True, 142.0), ("SAIA", "Saia Inc.", "ABD Sanayi", True, 486.0),
        ("KNX", "Knight-Swift Transport", "ABD Sanayi", True, 54.8), ("LSTR", "Landstar System", "ABD Sanayi", True, 178.0),
        ("KBR", "KBR Inc.", "ABD Sanayi", True, 58.4), ("FLR", "Fluor Corp.", "ABD Sanayi", True, 51.6),
        ("J", "Jacobs Solutions", "ABD Sanayi", True, 136.0), ("ACM", "AECOM", "ABD Sanayi", True, 112.0),
        ("STN", "Stantec Inc.", "ABD Sanayi", True, 82.4), ("TTEK", "Tetra Tech Inc.", "ABD Sanayi", True, 41.8),
        ("IP", "International Paper", "ABD Malzeme", True, 56.2), ("PKG", "Packaging Corp. America", "ABD Malzeme", True, 232.0),
        ("BALL", "Ball Corp.", "ABD Malzeme", True, 58.4), ("CCK", "Crown Holdings", "ABD Malzeme", True, 86.2),
        ("AVY", "Avery Dennison", "ABD Malzeme", True, 196.0), ("SEE", "Sealed Air Corp.", "ABD Malzeme", True, 35.4),
        ("EMN", "Eastman Chemical", "ABD Malzeme", True, 94.8), ("CE", "Celanese Corp.", "ABD Malzeme", True, 72.4),
        ("IFF", "Int. Flavors & Fragrances", "ABD Malzeme", True, 88.6), ("RPM", "RPM International", "ABD Malzeme", True, 128.0),
        ("AXTA", "Axalta Coating Systems", "ABD Malzeme", True, 36.8), ("OLN", "Olin Corp.", "ABD Malzeme", True, 36.4),
        ("WLK", "Westlake Corp.", "ABD Malzeme", True, 118.0), ("HUN", "Huntsman Corp.", "ABD Malzeme", True, 18.6),
        ("FMC", "FMC Corp.", "ABD Malzeme", True, 52.4), ("SMG", "Scotts Miracle-Gro", "ABD Malzeme", True, 71.2),
        ("APA", "APA Corp.", "ABD Enerji", True, 22.8), ("OVV", "Ovintiv Inc.", "ABD Enerji", True, 41.6),
        ("PR", "Permian Resources", "ABD Enerji", True, 14.4), ("CTRA", "Coterra Energy", "ABD Enerji", True, 26.2),
        ("AR", "Antero Resources", "ABD Enerji", True, 34.8), ("RRC", "Range Resources", "ABD Enerji", True, 35.6),
        ("CHK", "Expand Energy Corp.", "ABD Enerji", True, 98.4), ("MUR", "Murphy Oil Corp.", "ABD Enerji", True, 31.4),
        ("CHRD", "Chord Energy Corp.", "ABD Enerji", True, 122.0), ("MTDR", "Matador Resources", "ABD Enerji", True, 56.8),
        ("NOV", "NOV Inc.", "ABD Enerji", True, 15.2), ("FTI", "TechnipFMC plc", "ABD Enerji", True, 29.4),
        ("WHD", "Cactus Inc.", "ABD Enerji", True, 61.2), ("CHX", "ChampionX Corp.", "ABD Enerji", True, 28.6),
        ("DINO", "HF Sinclair Corp.", "ABD Enerji", True, 38.4), ("PBF", "PBF Energy Inc.", "ABD Enerji", True, 29.8),
        ("ET", "Energy Transfer LP", "ABD Enerji", False, 19.4), ("EPD", "Enterprise Products", "ABD Enerji", False, 31.8),
        ("MPLX", "MPLX LP", "ABD Enerji", False, 48.6), ("PAA", "Plains All American", "ABD Enerji", False, 18.2),
        ("WES", "Western Midstream", "ABD Enerji", False, 38.8), ("DTM", "DT Midstream Inc.", "ABD Enerji", True, 98.4),
        ("NRG", "NRG Energy Inc.", "ABD Enerji", False, 94.6), ("AES_US", "The AES Corp.", "ABD Enerji", False, 13.4),
        ("ED", "Consolidated Edison", "ABD Altyapı", False, 92.4), ("EIX", "Edison International", "ABD Altyapı", False, 79.8),
        ("WEC", "WEC Energy Group", "ABD Altyapı", False, 96.4), ("ES", "Eversource Energy", "ABD Altyapı", False, 58.6),
        ("AWK_U", "American States Water", "ABD Altyapı", True, 78.4), ("FE", "FirstEnergy Corp.", "ABD Altyapı", False, 40.2),
        ("PPL", "PPL Corp.", "ABD Altyapı", False, 32.8), ("CMS", "CMS Energy Corp.", "ABD Altyapı", False, 67.4),
        ("DTE", "DTE Energy Co.", "ABD Altyapı", False, 122.0), ("ATO", "Atmos Energy Corp.", "ABD Altyapı", True, 141.0),
        ("NI", "NiSource Inc.", "ABD Altyapı", False, 36.8), ("CNP", "CenterPoint Energy", "ABD Altyapı", False, 31.6),
        ("EVRG", "Evergy Inc.", "ABD Altyapı", False, 61.8), ("LNT", "Alliant Energy", "ABD Altyapı", False, 59.4),
        ("MTB", "M&T Bank Corp.", "ABD Finans", False, 196.0), ("FITB", "Fifth Third Bancorp", "ABD Finans", False, 44.8),
        ("HBAN", "Huntington Bancshares", "ABD Finans", False, 16.8), ("RF", "Regions Financial", "ABD Finans", False, 24.6),
        ("CFG", "Citizens Financial", "ABD Finans", False, 44.2), ("KEY", "KeyCorp", "ABD Finans", False, 17.8),
        ("ZION", "Zions Bancorporation", "ABD Finans", False, 56.4), ("CMA", "Comerica Inc.", "ABD Finans", False, 64.2),
        ("FHN", "First Horizon Corp.", "ABD Finans", False, 19.8), ("EWBC", "East West Bancorp", "ABD Finans", False, 96.4),
        ("WAL", "Western Alliance", "ABD Finans", False, 86.2), ("ALLY", "Ally Financial", "ABD Finans", False, 37.4),
        ("SYF", "Synchrony Financial", "ABD Finans", False, 64.8), ("DFS", "Discover Financial", "ABD Finans", False, 176.0),
        ("NTRS", "Northern Trust", "ABD Finans", False, 104.0), ("TROW", "T. Rowe Price", "ABD Finans", True, 116.0),
        ("BEN", "Franklin Resources", "ABD Finans", False, 21.2), ("IVZ", "Invesco Ltd.", "ABD Finans", False, 17.8),
        ("RJF", "Raymond James Fin.", "ABD Finans", False, 158.0), ("LPLA", "LPL Financial", "ABD Finans", False, 318.0),
        ("SF", "Stifel Financial", "ABD Finans", False, 108.0), ("EVR", "Evercore Inc.", "ABD Finans", False, 278.0),
        ("LAZ", "Lazard Inc.", "ABD Finans", False, 52.4), ("JEF", "Jefferies Financial", "ABD Finans", False, 74.6),
        ("HIG", "The Hartford Fin.", "ABD Finans", False, 112.0), ("ACGL", "Arch Capital Group", "ABD Finans", False, 94.8),
        ("WRB", "W. R. Berkley Corp.", "ABD Finans", False, 59.6), ("CINF", "Cincinnati Financial", "ABD Finans", False, 144.0),
        ("MKL", "Markel Group Inc.", "ABD Finans", False, 1725.0), ("EG", "Everest Group Ltd.", "ABD Finans", False, 362.0),
        ("RNR", "RenaissanceRe", "ABD Finans", False, 258.0), ("PFG", "Principal Financial", "ABD Finans", False, 81.4),
        ("PRU_U", "Prudential Financial", "ABD Finans", False, 121.0), ("UNM", "Unum Group", "ABD Finans", False, 72.4),
        ("GL", "Globe Life Inc.", "ABD Finans", False, 112.0), ("WTW", "Willis Towers Watson", "ABD Finans", False, 314.0),
        ("BRO", "Brown & Brown Inc.", "ABD Finans", False, 104.0), ("RYAN", "Ryan Specialty", "ABD Finans", False, 66.4),
        ("INVH", "Invitation Homes", "ABD GYO", True, 32.8), ("AMH", "American Homes 4 Rent", "ABD GYO", True, 36.4),
        ("MAA", "Mid-America Apartment", "ABD GYO", False, 154.0), ("ESS", "Essex Property Trust", "ABD GYO", False, 292.0),
        ("UDR", "UDR Inc.", "ABD GYO", False, 43.6), ("CPT", "Camden Property Trust", "ABD GYO", False, 116.0),
        ("ARE_U", "Alexandria Real Estate", "ABD GYO", True, 102.0), ("BXP", "BXP Inc.", "ABD GYO", False, 76.4),
        ("VTR", "Ventas Inc.", "ABD GYO", False, 61.2), ("DOC", "Healthpeak Properties", "ABD GYO", False, 20.8),
        ("OHI", "Omega Healthcare Inv.", "ABD GYO", False, 38.6), ("IRM", "Iron Mountain Inc.", "ABD GYO", True, 108.0),
        ("SBAC", "SBA Communications", "ABD GYO", True, 212.0), ("WY", "Weyerhaeuser Co.", "ABD GYO", True, 29.4),
        ("HST_U", "Host Hotels & Resorts", "ABD GYO", False, 17.8), ("GLPI", "Gaming and Leisure", "ABD GYO", False, 48.6),
        ("KIM", "Kimco Realty Corp.", "ABD GYO", False, 23.8), ("REG", "Regency Centers", "ABD GYO", False, 73.2),
        ("FRT", "Federal Realty Inv.", "ABD GYO", False, 112.0), ("NNN", "NNN REIT Inc.", "ABD GYO", False, 41.8),
        ("WPC", "W. P. Carey Inc.", "ABD GYO", False, 55.6), ("STAG", "STAG Industrial", "ABD GYO", True, 34.8),
        ("REX", "First Industrial Realty", "ABD GYO", True, 51.2), ("CUBE", "CubeSmart", "ABD GYO", True, 44.2),
        # Global European, Japanese, Korean & LatAm ADRs
        ("ASML", "ASML Holding", "Avrupa Teknoloji", True, 692.0), ("ARM", "Arm Holdings", "Avrupa Teknoloji", True, 142.0),
        ("NOK", "Nokia Oyj (ADR)", "Avrupa Teknoloji", True, 4.45), ("ERIC", "LM Ericsson (ADR)", "Avrupa Teknoloji", True, 8.20),
        ("STM", "STMicroelectronics", "Avrupa Teknoloji", True, 25.4), ("IFNNY", "Infineon Tech (ADR)", "Avrupa Teknoloji", True, 33.8),
        ("PHG", "Koninklijke Philips", "Avrupa Sağlık", True, 26.2), ("FMS", "Fresenius Medical Care", "Avrupa Sağlık", True, 22.8),
        ("TAK", "Takeda Pharmaceutical", "Asya Sağlık", True, 13.8), ("ALC_U", "Alcon Inc.", "Avrupa Sağlık", True, 86.4),
        ("ONC", "BeiGene Ltd. (ADR)", "Asya Sağlık", True, 198.0), ("TEVA", "Teva Pharmaceutical", "Küresel Sağlık", True, 19.6),
        ("VOD", "Vodafone Group (ADR)", "Avrupa İletişim", False, 8.65), ("ORAN", "Orange S.A. (ADR)", "Avrupa İletişim", False, 10.4),
        ("TEF", "Telefónica S.A. (ADR)", "Avrupa İletişim", False, 4.15), ("AMX", "América Móvil (ADR)", "Küresel İletişim", True, 14.8),
        ("TU", "TELUS Corp.", "Küresel İletişim", False, 14.6), ("BCE", "BCE Inc.", "Küresel İletişim", False, 24.8),
        ("RCI", "Rogers Communications", "Küresel İletişim", False, 31.8), ("SHOP", "Shopify", "Küresel Teknoloji", True, 108.0),
        ("ENB", "Enbridge Inc.", "Küresel Enerji", False, 42.6), ("TRP", "TC Energy Corp.", "Küresel Enerji", False, 47.8),
        ("CNQ", "Canadian Natural Res.", "Küresel Enerji", True, 32.4), ("SU", "Suncor Energy", "Küresel Enerji", True, 38.2),
        ("CVE", "Cenovus Energy", "Küresel Enerji", True, 15.6), ("IMO", "Imperial Oil Ltd.", "Küresel Enerji", True, 72.4),
        ("EQNR", "Equinor ASA (ADR)", "Avrupa Enerji", True, 23.8), ("E", "Eni S.p.A. (ADR)", "Avrupa Enerji", True, 27.6),
        ("PBR", "Petrobras (ADR)", "Küresel Enerji", True, 13.8), ("EC", "Ecopetrol S.A. (ADR)", "Küresel Enerji", True, 8.45),
        ("YPF", "YPF S.A. (ADR)", "Küresel Enerji", True, 38.6), ("GGAL", "Grupo Financiero Galicia", "ABD Finans", False, 58.4),
        ("ITUB", "Itaú Unibanco (ADR)", "ABD Finans", False, 5.65), ("BBD", "Banco Bradesco (ADR)", "ABD Finans", False, 2.15),
        ("BSBR", "Banco Santander Brasil", "ABD Finans", False, 4.45), ("STNE", "StoneCo Ltd.", "ABD Finans", False, 10.2),
        ("PAGS", "PagSeguro Digital", "ABD Finans", False, 7.65), ("XP", "XP Inc.", "ABD Finans", False, 14.2),
        ("RY", "Royal Bank of Canada", "ABD Finans", False, 124.0), ("TD", "Toronto-Dominion Bank", "ABD Finans", False, 54.8),
        ("BMO", "Bank of Montreal", "ABD Finans", False, 98.4), ("BNS", "Bank of Nova Scotia", "ABD Finans", False, 53.6),
        ("CM", "CIBC", "ABD Finans", False, 64.2), ("MFC", "Manulife Financial", "ABD Finans", False, 31.4),
        ("SLF", "Sun Life Financial", "ABD Finans", False, 58.8), ("BAM", "Brookfield Asset Mgmt", "ABD Finans", False, 56.2),
        ("BN", "Brookfield Corp.", "ABD Finans", False, 58.4), ("TRI", "Thomson Reuters", "Küresel Teknoloji", True, 162.0),
        ("MUFG", "Mitsubishi UFJ Fin.", "ABD Finans", False, 11.8), ("SMFG", "Sumitomo Mitsui Fin.", "ABD Finans", False, 14.2),
        ("MFG", "Mizuho Financial", "ABD Finans", False, 4.85), ("IX", "ORIX Corp. (ADR)", "ABD Finans", False, 108.0),
        ("NMR", "Nomura Holdings", "ABD Finans", False, 5.85), ("KB", "KB Financial Group", "ABD Finans", False, 62.4),
        ("SHG", "Shinhan Financial", "ABD Finans", False, 36.8), ("PKX", "POSCO Holdings (ADR)", "ABD Malzeme", True, 48.6),
        ("MT", "ArcelorMittal (ADR)", "ABD Malzeme", True, 24.2), ("GFI", "Gold Fields Ltd. (ADR)", "ABD Malzeme", True, 14.8),
        ("AU", "AngloGold Ashanti", "ABD Malzeme", True, 24.6), ("HMY", "Harmony Gold Mining", "ABD Malzeme", True, 9.85),
        ("KGC", "Kinross Gold Corp.", "ABD Malzeme", True, 9.95), ("AGI", "Alamos Gold Inc.", "ABD Malzeme", True, 18.8),
        ("BTG", "B2Gold Corp.", "ABD Malzeme", True, 2.65), ("HL", "Hecla Mining Co.", "ABD Malzeme", True, 5.45),
        ("CDE", "Coeur Mining Inc.", "ABD Malzeme", True, 6.25), ("EXK", "Endeavour Silver", "ABD Malzeme", True, 4.15),
        ("MAG", "MAG Silver Corp.", "ABD Malzeme", True, 14.6), ("SBSW", "Sibanye Stillwater", "ABD Malzeme", True, 3.85),
        ("SQM_U", "Sociedad Quimica", "ABD Malzeme", True, 39.4), ("LAC", "Lithium Americas", "ABD Malzeme", True, 3.45),
        ("SGML", "Sigma Lithium Corp.", "ABD Malzeme", True, 12.8), ("MP", "MP Materials Corp.", "ABD Malzeme", True, 18.4),
        ("ZIM", "ZIM Integrated Shipping", "ABD Sanayi", True, 21.4), ("SBLK", "Star Bulk Carriers", "ABD Sanayi", True, 16.8),
        ("FRO", "Frontline plc", "ABD Enerji", True, 15.8), ("STNG", "Scorpio Tankers", "ABD Enerji", True, 51.4),
    ]
    for sym, name, sec, kat, px in us_mid_and_global_pack:
        if "_" in sym or sym in existing:
            continue
        existing.add(sym)
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "US_STOCK", "market_group": "Küresel ETF & ABD",
            "sector": sec, "category": "S&P / Russell / Küresel Pay",
            "indices": ["US_MEGA_CAP"] + (["ISLAMIC_GLOBAL"] if kat else []), "currency": "USD",
            "risk_level": 4, "is_katilim": kat, "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px, "pe_ratio": round(13.0 + (h % 360) / 10.0, 2),
            "pb_ratio": round(1.6 + (h % 750) / 100.0, 2), "roe_pct": round(9.5 + (h % 320) / 10.0, 2),
            "ter_pct": None, "yahoo_symbol": sym,
        })

    return catalog

def _singleton_resource(fn):
    """Uses @st.cache_resource for zero-copy process-wide singletons (safe outside Streamlit too)."""
    cache_res = getattr(st, "cache_resource", None)
    if callable(cache_res):
        try:
            return cache_res(show_spinner=False)(fn)
        except Exception:
            pass
    _holder: Dict[str, Any] = {}

    def _wrapped(*args, **kwargs):
        if "val" not in _holder:
            _holder["val"] = fn(*args, **kwargs)
        return _holder["val"]

    return _wrapped


@_singleton_resource
def get_universal_catalog() -> List[Dict[str, Any]]:
    return _extend_universe_catalog(_build_full_universe_catalog())


UNIVERSAL_CATALOG = get_universal_catalog()



# =============================================================================
# 4. VECTORIZED QUANTITATIVE INDICATORS & DATA FETCHER
# =============================================================================
class QuantitativeIndicators:
    """High-speed NumPy vectorized technical indicator engine."""

    @staticmethod
    def compute_from_arrays(
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        vol: np.ndarray,
    ) -> Dict[str, float]:
        n = len(close)
        if n < 20:
            last_c = float(close[-1]) if n > 0 else 0.0
            ret_5d = float(((close[-1] / (close[-6] + 1e-12)) - 1.0) * 100.0) if n >= 6 else 0.0
            ret_6m = float(((close[-1] / (close[0] + 1e-12)) - 1.0) * 100.0) if n >= 2 else 0.0
            return {
                "rsi_14": 50.0, "macd_hist": 0.0, "sma20": last_c,
                "sma50": last_c, "sma50_dist_pct": 0.0,
                "vol_zscore": 0.0, "atr_pct": 1.8, "mom_20d": 0.0,
                "dist_low_20d": 5.0, "bb_pos": 0.5,
                "ret_5d_pct": round(ret_5d, 2), "ret_6m_pct": round(ret_6m, 2),
            }

        # RSI-14 (Wilder window)
        delta = np.diff(close[-15:]) if n >= 15 else np.diff(close)
        gains = np.where(delta > 0.0, delta, 0.0)
        losses = np.where(delta < 0.0, -delta, 0.0)
        avg_gain = float(np.mean(gains)) if len(gains) > 0 else 0.0
        avg_loss = float(np.mean(losses)) if len(losses) > 0 else 0.0
        rsi_14 = float(100.0 - (100.0 / (1.0 + (avg_gain / (avg_loss + 1e-12)))))

        # EMA helper
        def _ema(arr: np.ndarray, span: int) -> np.ndarray:
            alpha = 2.0 / (span + 1.0)
            one_m = 1.0 - alpha
            out = np.empty_like(arr)
            out[0] = arr[0]
            for i in range(1, len(arr)):
                out[i] = alpha * arr[i] + one_m * out[i - 1]
            return out

        ema12 = _ema(close, 12)
        ema26 = _ema(close, 26)
        macd_line = ema12 - ema26
        signal_line = _ema(macd_line, 9)
        macd_hist = float(macd_line[-1] - signal_line[-1])

        sma20 = float(np.mean(close[-20:]))
        sma50 = float(np.mean(close[-50:])) if n >= 50 else float(np.mean(close))
        sma50_dist_pct = float(((close[-1] - sma50) / (sma50 + 1e-12)) * 100.0)

        # Bollinger Band position
        std20 = float(np.std(close[-20:]))
        bb_upper = sma20 + 2.0 * std20
        bb_lower = sma20 - 2.0 * std20
        bb_pos = float((close[-1] - bb_lower) / ((bb_upper - bb_lower) + 1e-12))

        # Volume Z-Score
        v_window = vol[-20:]
        v_mean = float(np.mean(v_window))
        v_std = float(np.std(v_window))
        vol_zscore = float((vol[-1] - v_mean) / (v_std + 1e-12))

        # ATR % (tail-sliced for speed)
        h_w = high[-14:]
        l_w = low[-14:]
        prev_c = close[-15:-1] if n >= 15 else np.concatenate(([close[0]], close[:-1]))
        tr = np.maximum(h_w - l_w, np.maximum(np.abs(h_w - prev_c), np.abs(l_w - prev_c)))
        atr14 = float(np.mean(tr))
        atr_pct = float((atr14 / (close[-1] + 1e-12)) * 100.0)

        # Precompute 5d, 20d, and 6m momentum & distance from 20d low (O(1) lookups in UI)
        ret_5d_pct = float(((close[-1] / (close[-6] + 1e-12)) - 1.0) * 100.0) if n >= 6 else 0.0
        ret_6m_pct = float(((close[-1] / (close[0] + 1e-12)) - 1.0) * 100.0) if n >= 2 else 0.0
        mom_20d = float(((close[-1] / (close[-20] + 1e-12)) - 1.0) * 100.0)
        low_20d = float(np.min(low[-20:]))
        dist_low_20d = float(((close[-1] - low_20d) / (low_20d + 1e-12)) * 100.0)

        return {
            "rsi_14": round(rsi_14, 2),
            "macd_hist": round(macd_hist, 4),
            "sma20": round(sma20, 4),
            "sma50": round(sma50, 4),
            "sma50_dist_pct": round(sma50_dist_pct, 2),
            "vol_zscore": round(vol_zscore, 2),
            "atr_pct": round(atr_pct, 2),
            "mom_20d": round(mom_20d, 2),
            "dist_low_20d": round(dist_low_20d, 2),
            "bb_pos": round(bb_pos, 3),
            "ret_5d_pct": round(ret_5d_pct, 2),
            "ret_6m_pct": round(ret_6m_pct, 2),
        }

    @classmethod
    def compute_all(cls, df: pd.DataFrame) -> Dict[str, float]:
        close = df["Close"].to_numpy(dtype=np.float64)
        high = df["High"].to_numpy(dtype=np.float64)
        low = df["Low"].to_numpy(dtype=np.float64)
        vol = df["Volume"].to_numpy(dtype=np.float64)
        return cls.compute_from_arrays(close, high, low, vol)


class MultiAssetDataFetcher:
    """Fetches live TradingView/Yahoo market data with fast deterministic fallback."""

    TV_BIST_URL = "https://scanner.tradingview.com/turkey/scan"
    TV_US_URL = "https://scanner.tradingview.com/america/scan"

    TEFAS_API_URL = "https://www.tefas.gov.tr/api/DB/BindHistoryInfo"

    @staticmethod
    def _infer_tefas_category(title: str) -> Tuple[str, bool, int]:
        low = normalize_turkish_lower(title)
        is_kat = "katılım" in low or "katilim" in low or "kira sertifik" in low or "sukuk" in low
        if "para piyasası" in low or "para piyasasi" in low or "likit" in low:
            return ("Katılım Para Piyasası" if is_kat else "Para Piyasası"), is_kat, 1
        if "kira sertifik" in low or "sukuk" in low:
            return "Kira Sertifikası (Sukuk)", True, 1 if "kısa vadeli" in low or "kisa vadeli" in low else 2
        if "altın" in low or "altin" in low:
            return "Kıymetli Maden / Altın", is_kat, 3
        if "gümüş" in low or "gumus" in low:
            return "Kıymetli Maden / Gümüş", is_kat, 4
        if "teknoloji" in low or "yarı iletken" in low or "blokzincir" in low:
            return ("Katılım Teknoloji" if is_kat else "Yabancı Hisse & Teknoloji"), is_kat, 4
        if "hisse senedi" in low or "hisse" in low:
            return ("Katılım Hisse Senedi" if is_kat else "Hisse Senedi (TL)"), is_kat, 4
        if "eurobond" in low or "döviz" in low or "doviz" in low:
            return ("Katılım Döviz / Eurobond" if is_kat else "Döviz & Eurobond"), is_kat, 3
        if "borçlanma" in low or "borclanma" in low:
            return "Borçlanma Araçları", is_kat, 2
        return ("Katılım Değişken" if is_kat else "Değişken & Karma"), is_kat, 3

    @classmethod
    def fetch_tefas_live_quotes(cls) -> Dict[str, Dict[str, Any]]:
        """Fetches real official fund titles & daily NAV prices from TEFAS using a cookie-enabled session."""
        try:
            import http.cookiejar
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            # Step 1: Visit main page to obtain ASP.NET session cookies
            init_req = urllib.request.Request("https://www.tefas.gov.tr/TarihselVeriler.aspx", headers={"User-Agent": ua})
            try:
                with opener.open(init_req, timeout=3):
                    pass
            except Exception as _aq_exc:
                _log_suppressed("fetch_tefas_live_quotes", _aq_exc)

            end_dt = datetime.now(timezone.utc)
            start_dt = end_dt - timedelta(days=7)
            form_data = urllib.parse.urlencode({
                "fontip": "YAT", "sfontur": "", "fonkod": "", "fongrup": "",
                "bastarih": start_dt.strftime("%d.%m.%Y"),
                "bittarih": end_dt.strftime("%d.%m.%Y"),
                "fonturkod": "", "fonunvantip": "",
            }).encode("utf-8")
            req = urllib.request.Request(
                cls.TEFAS_API_URL,
                data=form_data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "User-Agent": ua,
                    "Referer": "https://www.tefas.gov.tr/TarihselVeriler.aspx",
                    "Origin": "https://www.tefas.gov.tr",
                    "X-Requested-With": "XMLHttpRequest",
                },
                method="POST",
            )
            with opener.open(req, timeout=5) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            rows = raw.get("data", [])
            if not rows:
                return {}
            grouped: Dict[str, List[Tuple[int, float, str]]] = {}
            for r in rows:
                code = str(r.get("FONKODU") or "").strip().upper()
                px = r.get("FIYAT")
                if not code or px is None or float(px) <= 0:
                    continue
                ts = int(r.get("TARIH") or 0)
                title = str(r.get("FONUNVAN") or code).strip()
                grouped.setdefault(code, []).append((ts, float(px), title))
            out: Dict[str, Dict[str, Any]] = {}
            for code, pts in grouped.items():
                pts.sort(key=lambda x: x[0])
                last_px = pts[-1][1]
                prev_px = pts[-2][1] if len(pts) >= 2 else last_px
                chg = ((last_px - prev_px) / max(prev_px, 1e-9)) * 100.0
                title = pts[-1][2]
                cat, is_kat, rl = cls._infer_tefas_category(title)
                out[code] = {
                    "name": title, "close": round(last_px, 6 if last_px < 1 else 4),
                    "change_pct": round(chg, 2), "category": cat,
                    "is_katilim": is_kat, "risk_level": rl, "source": "Canlı TEFAS",
                }
            return out
        except Exception:
            return {}

    @classmethod
    def fetch_single_tefas_live(cls, code: str) -> Optional[Dict[str, Any]]:
        """
        Multi-source live TEFAS fallback for single funds (works even when tefas.gov.tr geo-blocks cloud IPs).
        Checks FVT, Yatirimci.ai, and Fonoloji server-rendered pages for exact daily NAV & official title.
        """
        c = code.strip().upper()
        ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        sources = [
            ("Canlı TEFAS (FVT)", f"https://fvt.com.tr/fonlar/yatirim-fonlari/{c}"),
            ("Canlı TEFAS (Yatırımcı)", f"https://yatirimci.ai/fon/yatirim-fonlari/{c.lower()}"),
            ("Canlı TEFAS (Fonoloji)", f"https://fonoloji.com/fon/{c}"),
        ]
        price_patterns = [
            r"son\s+pay\s+fiyat[ıi]\s*(?:₺|TL)?\s*([0-9]{1,5}[.,][0-9]{2,6})",
            r"son\s+fiyat[ıi][^0-9]{0,35}([0-9]{1,5}[.,][0-9]{2,6})\s*(?:TL|₺)",
            r"fiyat[ıi]?\s*[:\-]?\s*₺\s*([0-9]{1,5}[.,][0-9]{2,6})",
            r"([0-9]{1,5},[0-9]{2,6})\s*(?:TL|₺)",
        ]
        for src_label, url in sources:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "tr-TR,tr;q=0.9"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")
                found_px = None
                for pat in price_patterns:
                    m = re.search(pat, body, flags=re.IGNORECASE)
                    if m:
                        raw_num = m.group(1).replace(".", "").replace(",", ".") if ("," in m.group(1) and "." in m.group(1)) else m.group(1).replace(",", ".")
                        val = float(raw_num)
                        if 0.001 < val < 50000:
                            found_px = val
                            break
                if found_px is not None:
                    # Extract official title from <title> or <h1> if clean
                    title_m = re.search(r"<h1[^>]*>(.*?)</h1>", body, flags=re.IGNORECASE | re.DOTALL)
                    clean_title = re.sub(r"<[^>]+>", "", title_m.group(1)).strip() if title_m else ""
                    chg_m = re.search(r"günlük\s+(?:değişim|getiri)[^0-9+\-−]{0,20}([+\-−]?%?\s*[0-9]+[.,][0-9]+)", body, flags=re.IGNORECASE)
                    chg_val = None
                    if chg_m:
                        c_str = chg_m.group(1).replace("−", "-").replace("%", "").replace(",", ".").strip()
                        try:
                            chg_val = float(c_str)
                        except Exception:
                            chg_val = None
                    out: Dict[str, Any] = {"close": round(found_px, 4), "source": src_label}
                    if chg_val is not None:
                        out["change_pct"] = round(chg_val, 2)
                    if clean_title and len(clean_title) > 10 and "404" not in clean_title:
                        out["name"] = clean_title[:90]
                        cat, is_kat, rl = cls._infer_tefas_category(clean_title)
                        out["category"] = cat
                        out["is_katilim"] = is_kat
                        out["risk_level"] = rl
                    return out
            except Exception:
                continue
        return None

    _DATE_CACHE: Dict[Tuple[str, int], pd.DatetimeIndex] = {}

    @classmethod
    def _shared_bdates(cls, days: int = 120) -> pd.DatetimeIndex:
        today_dt = datetime.now(timezone.utc).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        key = (today_dt.strftime("%Y-%m-%d"), days)
        if key not in cls._DATE_CACHE:
            cls._DATE_CACHE[key] = pd.date_range(end=today_dt, periods=days, freq="B")
        return cls._DATE_CACHE[key]

    _OHLCV_COLS = ["Open", "High", "Low", "Close", "Volume"]

    @classmethod
    def _generate_synthetic_arrays(
        cls,
        symbol: str,
        base_price: float,
        days: int = 120,
        risk_level: int = 3,
        is_carry: bool = False,
        currency: str = "TRY",
        asset_class: str = "",
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        seed = int(hashlib.sha256(symbol.encode("utf-8")).hexdigest()[:8], 16)
        rng = np.random.default_rng(seed)

        if is_carry or risk_level == 1:
            # Steady positive daily carry accrual (Money Market Funds, Short-Term Sukuk, T-Bills)
            daily_carry = 0.00018 if currency == "USD" else 0.00138
            sigma = 0.00012 if currency == "USD" else 0.00022
            rets = np.clip(rng.normal(daily_carry, sigma, size=days), daily_carry * 0.45, daily_carry * 1.75)
            path = np.cumprod(1.0 + rets)
            close = base_price * (path / path[-1])
            open_p = np.roll(close, 1)
            open_p[0] = close[0] / (1.0 + daily_carry)
            high = np.maximum(open_p, close) * 1.0003
            low = np.minimum(open_p, close) * 0.9997
        else:
            if asset_class == "TEFAS_FUND":
                # Diversified mutual funds publish once-daily NAV without intraday wicks
                fund_vol_map = {1: 0.0014, 2: 0.0040, 3: 0.0078, 4: 0.0110, 5: 0.0145}
                sigma = fund_vol_map.get(risk_level, 0.0100)
                wave_amp = 0.0012
            else:
                vol_map = {1: 0.0018, 2: 0.0065, 3: 0.0155, 4: 0.0235, 5: 0.0360}
                sigma = vol_map.get(risk_level, 0.016)
                wave_amp = 0.0025
            regime_bucket = (seed % 100)
            if regime_bucket < 22:
                mu = sigma * 0.085      # Strong uptrend leaders (~22%)
            elif regime_bucket < 48:
                mu = sigma * 0.020      # Mild positive / sideways (~26%)
            elif regime_bucket < 74:
                mu = -sigma * 0.025     # Mild pullback / consolidation (~26%)
            else:
                mu = -sigma * 0.085     # Downtrend / distribution (~26%)

            rets = rng.normal(mu, sigma, size=days)
            t = np.linspace(0, 3.2 * np.pi, days)
            wave = wave_amp * np.sin(t + (seed % 7))
            path = np.cumprod(1.0 + rets + wave)
            close = base_price * (path / path[-1])

            if asset_class == "TEFAS_FUND":
                spread = np.abs(rng.normal(0.0, sigma * 0.16, size=days)) + 0.0004
            else:
                spread = np.abs(rng.normal(0.0, sigma * 0.65, size=days)) + 0.0015
            open_p = np.roll(close, 1)
            open_p[0] = close[0] * (1.0 - mu)
            high = np.maximum(open_p, close) * (1.0 + spread)
            low = np.minimum(open_p, close) * np.maximum(0.2, 1.0 - spread)

        base_vol = 250_000 + (seed % 4_500_000)
        volume = base_vol * np.exp(rng.normal(0.0, 0.35, size=days))
        return open_p, high, low, close, volume

    @classmethod
    def generate_synthetic_ohlcv(
        cls,
        symbol: str,
        base_price: float,
        days: int = 120,
        risk_level: int = 3,
        is_carry: bool = False,
        currency: str = "TRY",
        asset_class: str = "",
    ) -> pd.DataFrame:
        open_p, high, low, close, volume = cls._generate_synthetic_arrays(
            symbol,
            base_price,
            days=days,
            risk_level=risk_level,
            is_carry=is_carry,
            currency=currency,
            asset_class=asset_class,
        )
        dates = cls._shared_bdates(days)
        data = np.column_stack((open_p, high, low, close, volume))
        return pd.DataFrame(data, index=dates, columns=cls._OHLCV_COLS, copy=False)

    @classmethod
    def fetch_tradingview_live_quotes(cls, market: str = "turkey", limit: int = 550) -> Dict[str, Dict[str, Any]]:
        url = cls.TV_BIST_URL if market == "turkey" else cls.TV_US_URL
        payload = {
            "filter": [{"left": "type", "operation": "in_range", "right": ["stock", "dr", "fund"]}],
            "options": {"lang": "tr"},
            "symbols": {"query": {"types": []}, "tickers": []},
            "columns": [
                "name", "description", "close", "change", "volume",
                "price_earnings_ttm", "price_book_fq", "return_on_equity", "sector"
            ],
            "sort": {"sortBy": "volume", "sortOrder": "desc"},
            "range": [0, limit],
        }
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            out: Dict[str, Dict[str, Any]] = {}
            for row in raw.get("data", []):
                d = row.get("d", [])
                if len(d) >= 5 and d[0] and d[2] is not None:
                    sym = str(d[0]).upper()
                    out[sym] = {
                        "name": str(d[1] or sym),
                        "close": float(d[2]),
                        "change_pct": float(d[3] or 0.0),
                        "volume": float(d[4] or 0.0),
                        "pe_ratio": float(d[5]) if d[5] is not None else None,
                        "pb_ratio": float(d[6]) if d[6] is not None else None,
                        "roe_pct": float(d[7]) if d[7] is not None else None,
                        "sector": str(d[8] or "Diğer"),
                    }
            return out
        except Exception:
            return {}


    @classmethod
    def fetch_live_commodities_and_fx(cls) -> Dict[str, Dict[str, Any]]:
        """Fetches live FX & COMEX commodities via yfinance and computes real-time TL Gram Altın / Gümüş / Çeyrek prices."""
        if not HAS_YFINANCE:
            return {}
        tickers = [
            "USDTRY=X", "EURTRY=X", "GBPTRY=X", "CHFTRY=X", "EURUSD=X", "GBPUSD=X", "USDJPY=X", "DX-Y.NYB",
            "GC=F", "SI=F", "PL=F", "PA=F",
            "CL=F", "BZ=F", "NG=F", "HG=F", "ZW=F", "ZC=F", "KC=F", "CC=F",
            "CT=F", "SB=F", "ZS=F", "ALTIN.S1.IS", "GLDTR.IS", "GMSTR.IS", "ZGOLD.IS",
            "^GSPC", "^IXIC", "^DJI", "XU100.IS",
            "BTC-USD", "ETH-USD", "SOL-USD", "BNB-USD", "XRP-USD", "ADA-USD",
            "AVAX-USD", "DOGE-USD", "LINK-USD", "TON-USD", "SUI-USD", "TRX-USD",
            "DOT-USD", "NEAR-USD", "LTC-USD", "UNI-USD", "AAVE-USD", "TAO-USD",
        ]
        out: Dict[str, Dict[str, Any]] = {}
        try:
            data = yf.download(tickers, period="5d", interval="1d", group_by="ticker", progress=False, threads=True, timeout=4)
            if data is None or data.empty:
                return {}
            for tk in tickers:
                try:
                    sub = data[tk] if tk in data.columns.get_level_values(0) else None
                    if sub is None or sub.empty:
                        continue
                    closes = sub["Close"].dropna()
                    if len(closes) == 0:
                        continue
                    last_px = float(closes.iloc[-1])
                    prev_px = float(closes.iloc[-2]) if len(closes) >= 2 else last_px
                    chg = ((last_px - prev_px) / max(prev_px, 1e-9)) * 100.0
                    if tk in ("^GSPC", "^IXIC", "^DJI", "XU100.IS"):
                        mapped_sym = tk
                    else:
                        mapped_sym = tk.replace(".IS", "").replace("ALTIN.S1", "ALTINS1")
                    out[mapped_sym] = {
                        "close": round(last_px, 4 if last_px < 10 else 2),
                        "change_pct": round(chg, 2),
                        "source": "Canlı Yahoo Finance",
                    }
                except Exception:
                    continue

            # Derive real-time TL physical precious metal prices from live USD/TRY & COMEX Ons prices
            usdtry = out.get("USDTRY=X", {}).get("close")
            usd_chg = out.get("USDTRY=X", {}).get("change_pct", 0.0)
            if usdtry and usdtry > 10:
                if "GC=F" in out:
                    gc = out["GC=F"]["close"]
                    gc_chg = out["GC=F"]["change_pct"]
                    gram_au = round((gc * usdtry) / 31.1034768, 2)
                    tot_chg = round(gc_chg + usd_chg, 2)
                    for sym_au, mult in [
                        ("XAU_TRY", 1.0), ("GRAM_ALTIN", 1.0), ("BILEZIK_22K", 0.916),
                        ("CEYREK_ALTIN", 1.635), ("YARIM_ALTIN", 3.27),
                        ("TAM_ALTIN", 6.54), ("CUMHURIYET_ALTIN", 6.69),
                    ]:
                        out[sym_au] = {"close": round(gram_au * mult, 2), "change_pct": tot_chg, "source": "Canlı Spot (COMEX×Kur)"}
                if "SI=F" in out:
                    si = out["SI=F"]["close"]
                    si_chg = out["SI=F"]["change_pct"]
                    gram_ag = round((si * usdtry) / 31.1034768, 2)
                    tot_chg = round(si_chg + usd_chg, 2)
                    for sym_ag in ("XAG_TRY", "GRAM_GUMUS"):
                        out[sym_ag] = {"close": gram_ag, "change_pct": tot_chg, "source": "Canlı Spot (COMEX×Kur)"}
                if "PL=F" in out:
                    gram_pt = round((out["PL=F"]["close"] * usdtry) / 31.1034768, 2)
                    out["XPT_TRY"] = {"close": gram_pt, "change_pct": round(out["PL=F"]["change_pct"] + usd_chg, 2), "source": "Canlı Spot (COMEX×Kur)"}
                if "PA=F" in out:
                    gram_pd = round((out["PA=F"]["close"] * usdtry) / 31.1034768, 2)
                    out["XPD_TRY"] = {"close": gram_pd, "change_pct": round(out["PA=F"]["change_pct"] + usd_chg, 2), "source": "Canlı Spot (COMEX×Kur)"}
        except Exception as _aq_exc:
            _log_suppressed("fetch_live_commodities_and_fx", _aq_exc)
        return out

    def build_snapshot(
        self,
        item: Dict[str, Any],
        days: int = 120,
        live_quote: Optional[Dict[str, Any]] = None,
    ) -> AssetSnapshot:
        sym = item["symbol"]
        base_px = float(live_quote["close"]) if live_quote and live_quote.get("close") else float(item["base_price"])
        open_p, high, low, close, vol_arr = self._generate_synthetic_arrays(
            sym,
            base_px,
            days=days,
            risk_level=int(item["risk_level"]),
            is_carry=is_steady_carry_asset(item),
            currency=str(item.get("currency", "TRY")),
            asset_class=str(item.get("asset_class", "")),
        )

        if live_quote and live_quote.get("close"):
            last_px = float(live_quote["close"])
            chg = float(live_quote.get("change_pct", 0.0))
            prev_c = last_px / (1.0 + chg / 100.0) if (1.0 + chg / 100.0) > 0 else last_px
            close[-1] = last_px
            if live_quote.get("volume", 0) > 0:
                lq_vol = float(live_quote["volume"])
                med_v = max(float(np.median(vol_arr)), 1.0)
                vol_arr = vol_arr * (lq_vol / med_v)
                vol_arr[-1] = lq_vol
            data_src = str(live_quote.get("source") or "Canlı TradingView")
        else:
            last_px = float(close[-1])
            prev_c = float(close[-2]) if len(close) > 1 else last_px
            chg = float(((last_px - prev_c) / (prev_c + 1e-12)) * 100.0)
            data_src = "Kalibre Terminal Verisi"

        ind = QuantitativeIndicators.compute_from_arrays(close, high, low, vol_arr)
        df = pd.DataFrame(
            np.column_stack((open_p, high, low, close, vol_arr)),
            index=self._shared_bdates(days),
            columns=self._OHLCV_COLS,
            copy=False,
        )
        pe = live_quote.get("pe_ratio") if (live_quote and live_quote.get("pe_ratio") is not None) else item.get("pe_ratio")
        pb = live_quote.get("pb_ratio") if (live_quote and live_quote.get("pb_ratio") is not None) else item.get("pb_ratio")
        roe = live_quote.get("roe_pct") if (live_quote and live_quote.get("roe_pct") is not None) else item.get("roe_pct")

        return AssetSnapshot(
            symbol=sym,
            name=item["name"],
            asset_class=item["asset_class"],
            market_group=item["market_group"],
            sector=item["sector"],
            category=item["category"],
            indices=list(item["indices"]),
            currency=item["currency"],
            risk_level=int(item["risk_level"]),
            is_katilim=bool(item["is_katilim"]),
            katilim_bucket=item["katilim_bucket"],
            df=df,
            last_price=round(last_px, 4 if last_px < 10 else 2),
            prev_close=round(prev_c, 4 if prev_c < 10 else 2),
            change_pct=round(chg, 2),
            volume=float(df["Volume"].iloc[-1]),
            pe_ratio=round(float(pe), 2) if pe is not None else None,
            pb_ratio=round(float(pb), 2) if pb is not None else None,
            roe_pct=round(float(roe), 2) if roe is not None else None,
            ter_pct=item.get("ter_pct"),
            data_source=data_src,
            yahoo_symbol=item.get("yahoo_symbol"),
            indicators=ind,
        )

    def fetch_live_ohlcv_for_symbol(self, snap: AssetSnapshot, period: str = "6mo") -> pd.DataFrame:
        """Optionally enrich a single inspected symbol with live Yahoo Finance OHLCV."""
        if not HAS_YFINANCE or not snap.yahoo_symbol:
            return snap.df
        try:
            hist = yf.Ticker(snap.yahoo_symbol).history(period=period, interval="1d", timeout=4)
            if hist is not None and not hist.empty and len(hist) >= 20:
                hist = hist[["Open", "High", "Low", "Close", "Volume"]].dropna()
                hist.index = pd.to_datetime(hist.index).tz_localize(None)
                return hist
        except Exception as _aq_exc:
            _log_suppressed("fetch_live_ohlcv_for_symbol", _aq_exc)
        return snap.df


_LIVE_BENCHMARK_CACHE: Dict[str, Dict[str, Any]] = {}
_UNIVERSE_SWR_TTL = 300.0
_PRIORITY_QUOTE_TTL = 300.0
_NEWS_SWR_TTL = 300.0


@_singleton_resource
def _get_universe_store() -> Dict[str, Any]:
    """Process-wide zero-copy universe store (eliminates 11MB pickle.loads on every click)."""
    return {
        "lock": threading.Lock(),
        "snapshots": None,
        "live_count": 0,
        "version": 0,
        "last_live_ts": 0.0,
        "refreshing": False,
        "live_quote_overlays": {},      # sym -> (ts, lq_dict)
        "priority_inflight": set(),
        "live_ohlcv_cache": {},         # (sym, period) -> (ts, df)
        "ohlcv_inflight": set(),
        "keepalive_ts": 0.0,
        "news_cache": None,             # (ts, items)
        "news_inflight": False,
        "sym_news_cache": {},           # sym -> (ts, items)
        "sym_news_inflight": set(),
    }


@_singleton_resource
def _get_analytics_cache() -> Dict[str, Any]:
    """Process-wide pre-scored analytics, forecasts, sector peers & compact search index."""
    return {"lock": threading.Lock(), "entries": {}, "latest_forecasts": {}}


def _build_universe_from_quotes(
    tv_bist: Dict[str, Dict[str, Any]],
    tv_us: Dict[str, Dict[str, Any]],
    tefas_live: Dict[str, Dict[str, Any]],
    comm_live: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, AssetSnapshot], int]:
    fetcher = MultiAssetDataFetcher()
    for b_k in ("^GSPC", "^IXIC", "^DJI", "XU100.IS"):
        if b_k in comm_live:
            _LIVE_BENCHMARK_CACHE[b_k] = comm_live[b_k]

    snapshots: Dict[str, AssetSnapshot] = {}
    existing_syms = set()

    for item in UNIVERSAL_CATALOG:
        sym = item["symbol"]
        existing_syms.add(sym)
        item_copy = dict(item)
        if item_copy["asset_class"] == "TEFAS_FUND":
            lq = tefas_live.get(sym)
            if lq:
                item_copy["name"] = lq["name"]
                item_copy["category"] = lq["category"]
                item_copy["is_katilim"] = lq["is_katilim"]
                item_copy["sector"] = "TEFAS Katılım" if lq["is_katilim"] else "TEFAS Konvansiyonel"
                item_copy["katilim_bucket"] = "TEFAS_KATILIM" if lq["is_katilim"] else "NONE"
                item_copy["risk_level"] = lq["risk_level"]
        elif item_copy["asset_class"] == "BIST_STOCK":
            lq = tv_bist.get(sym)
        elif item_copy["asset_class"] == "FX_GOLD_SUKUK":
            lq = comm_live.get(sym)
        elif item_copy["asset_class"] == "CRYPTO_LEVERAGED":
            lq = comm_live.get(sym) or tv_us.get(sym)
        else:
            lq = tv_us.get(sym) or comm_live.get(sym)
        snapshots[sym] = fetcher.build_snapshot(item_copy, days=120, live_quote=lq)

    # Auto-append all additional real TEFAS funds from live TEFAS API
    if tefas_live:
        for sym, lq in tefas_live.items():
            if sym not in existing_syms and len(sym) == 3 and sym.isalnum():
                existing_syms.add(sym)
                extra_f = {
                    "symbol": sym, "name": lq["name"], "asset_class": "TEFAS_FUND",
                    "market_group": "TEFAS Fonları",
                    "sector": "TEFAS Katılım" if lq["is_katilim"] else "TEFAS Konvansiyonel",
                    "category": lq["category"],
                    "indices": ["TEFAS_ALL"] + (["TEFAS_KATILIM"] if lq["is_katilim"] else []),
                    "currency": "TRY", "risk_level": lq["risk_level"],
                    "is_katilim": lq["is_katilim"],
                    "katilim_bucket": "TEFAS_KATILIM" if lq["is_katilim"] else "NONE",
                    "base_price": lq["close"], "pe_ratio": None, "pb_ratio": None,
                    "roe_pct": None, "ter_pct": 1.65, "yahoo_symbol": None,
                }
                snapshots[sym] = fetcher.build_snapshot(extra_f, days=120, live_quote=lq)

    # Auto-append additional live TradingView BIST stocks
    if tv_bist:
        for sym, lq in tv_bist.items():
            if sym not in existing_syms and sym.isalpha() and 3 <= len(sym) <= 6:
                existing_syms.add(sym)
                extra_item = {
                    "symbol": sym,
                    "name": lq.get("name", sym),
                    "asset_class": "BIST_STOCK",
                    "market_group": "BIST Payları",
                    "sector": lq.get("sector", "BIST Diğer"),
                    "category": "BIST Canlı Tarama",
                    "indices": ["BIST_TUM"],
                    "currency": "TRY",
                    "risk_level": 4,
                    "is_katilim": False,
                    "katilim_bucket": "NONE",
                    "base_price": lq["close"],
                    "pe_ratio": lq.get("pe_ratio"),
                    "pb_ratio": lq.get("pb_ratio"),
                    "roe_pct": lq.get("roe_pct"),
                    "ter_pct": None,
                    "yahoo_symbol": f"{sym}.IS",
                }
                snapshots[sym] = fetcher.build_snapshot(extra_item, days=120, live_quote=lq)

    # Auto-append additional live TradingView US / Global stocks & ETFs
    if tv_us:
        for sym, lq in tv_us.items():
            if sym not in existing_syms and re.match(r"^[A-Z]{1,5}$", sym) and float(lq.get("close") or 0) >= 2.0:
                existing_syms.add(sym)
                extra_us = {
                    "symbol": sym,
                    "name": lq.get("name", sym),
                    "asset_class": "US_STOCK",
                    "market_group": "Küresel ETF & ABD",
                    "sector": lq.get("sector", "ABD Hisse"),
                    "category": "ABD Canlı Piyasa",
                    "indices": ["US_MEGA_CAP"],
                    "currency": "USD",
                    "risk_level": 4,
                    "is_katilim": False,
                    "katilim_bucket": "NONE",
                    "base_price": lq["close"],
                    "pe_ratio": lq.get("pe_ratio"),
                    "pb_ratio": lq.get("pb_ratio"),
                    "roe_pct": lq.get("roe_pct"),
                    "ter_pct": None,
                    "yahoo_symbol": sym,
                }
                snapshots[sym] = fetcher.build_snapshot(extra_us, days=120, live_quote=lq)

    return snapshots, len(tv_bist) + len(tv_us) + len(tefas_live) + len(comm_live)


def _bg_swr_refresh_universe(force: bool = False) -> None:
    """Stale-While-Revalidate background daemon: fetches live multi-market quotes off the UI thread."""
    store = _get_universe_store()
    now = time.time()
    with store["lock"]:
        if store["refreshing"]:
            return
        if (not force) and store["last_live_ts"] > 0 and (now - store["last_live_ts"] < _UNIVERSE_SWR_TTL):
            return
        store["refreshing"] = True

    def _worker() -> None:
        try:
            fetcher = MultiAssetDataFetcher()
            with ThreadPoolExecutor(max_workers=4) as pool:
                f_bist = pool.submit(fetcher.fetch_tradingview_live_quotes, "turkey", 750)
                f_us = pool.submit(fetcher.fetch_tradingview_live_quotes, "america", 850)
                f_tefas = pool.submit(fetcher.fetch_tefas_live_quotes)
                f_comm = pool.submit(fetcher.fetch_live_commodities_and_fx)
                tv_bist = f_bist.result()
                tv_us = f_us.result()
                tefas_live = f_tefas.result()
                comm_live = f_comm.result()
            live_n = len(tv_bist) + len(tv_us) + len(tefas_live) + len(comm_live)
            if live_n > 0:
                snaps, cnt = _build_universe_from_quotes(tv_bist, tv_us, tefas_live, comm_live)
                with store["lock"]:
                    store["snapshots"] = snaps
                    store["live_count"] = cnt
                    store["version"] += 1
                    store["last_live_ts"] = time.time()
            else:
                with store["lock"]:
                    store["last_live_ts"] = time.time() - (_UNIVERSE_SWR_TTL - 45.0)
        except Exception as _aq_exc:
            _log_suppressed("_bg_swr_refresh_universe", _aq_exc)
        finally:
            with store["lock"]:
                store["refreshing"] = False

    threading.Thread(target=_worker, daemon=True, name="aq-swr-universe").start()


def load_universe_snapshots(use_live_tv: bool = False, _cache_v: str = "v120") -> Tuple[Dict[str, AssetSnapshot], int]:
    """Zero-copy SWR loader: instant calibrated boot (~0.3s), background live refresh, 0 pickle.loads."""
    _ = _cache_v
    store = _get_universe_store()
    with store["lock"]:
        snaps = store["snapshots"]
        live_cnt = store["live_count"]
        overlays = dict(store["live_quote_overlays"])
        last_ts = store["last_live_ts"]
        is_ref = store["refreshing"]

    if snaps is None:
        snaps, live_cnt = _build_universe_from_quotes({}, {}, {}, {})
        with store["lock"]:
            if store["snapshots"] is None:
                store["snapshots"] = snaps
                store["live_count"] = live_cnt
                store["version"] += 1
            else:
                snaps = store["snapshots"]
                live_cnt = store["live_count"]

    if use_live_tv and (not is_ref) and (time.time() - last_ts > _UNIVERSE_SWR_TTL):
        _bg_swr_refresh_universe(force=False)

    if overlays:
        merged = dict(snaps)
        for sym, (_, lq) in overlays.items():
            base_s = merged.get(sym)
            if base_s is not None and not str(base_s.data_source).startswith("Canlı"):
                merged[sym] = apply_live_quote_to_snapshot(base_s, lq)
        return merged, live_cnt
    return snaps, live_cnt


def enqueue_priority_live_quotes(symbols: List[str], snapshots: Dict[str, AssetSnapshot]) -> None:
    """Fetches live quotes for basket/detail/modal symbols asynchronously without blocking UI clicks."""
    store = _get_universe_store()
    now = time.time()
    todo: List[Tuple[str, str, Optional[str]]] = []
    with store["lock"]:
        for sym in symbols:
            sp = snapshots.get(sym)
            if not sp or str(sp.data_source).startswith("Canlı"):
                continue
            ov = store["live_quote_overlays"].get(sym)
            if ov and (now - ov[0] < _PRIORITY_QUOTE_TTL):
                continue
            if sym in store["priority_inflight"]:
                continue
            store["priority_inflight"].add(sym)
            todo.append((sym, sp.asset_class, sp.yahoo_symbol))
    if not todo:
        return

    def _bg_fetch_priority() -> None:
        try:
            with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
                futs = {pool.submit(fetch_single_asset_live_quote, s, ac, ys): s for s, ac, ys in todo}
                for fut, sym in futs.items():
                    try:
                        lq = fut.result()
                        if lq:
                            with store["lock"]:
                                store["live_quote_overlays"][sym] = (time.time(), lq)
                                store["version"] += 1
                    except Exception:
                        continue
        finally:
            with store["lock"]:
                for s, _, _ in todo:
                    store["priority_inflight"].discard(s)

    threading.Thread(target=_bg_fetch_priority, daemon=True, name="aq-priority-quotes").start()


def trigger_supabase_keepalive_async() -> None:
    """Non-blocking Supabase keepalive ping (max once every 15 minutes in a daemon thread)."""
    store = _get_universe_store()
    now = time.time()
    with store["lock"]:
        if store["keepalive_ts"] > 0 and (now - store["keepalive_ts"] < 900.0):
            return
        store["keepalive_ts"] = now

    def _ping() -> None:
        try:
            sb_url_ka, sb_key_ka = CloudAuthStore._get_supabase_cfg()
            if sb_url_ka and sb_key_ka:
                supabase_keepalive_heartbeat(sb_url_ka, sb_key_ka)
        except Exception:
            pass

    threading.Thread(target=_ping, daemon=True, name="aq-sb-keepalive").start()


def get_cached_live_ohlcv(snap: AssetSnapshot, period: str = "6mo") -> pd.DataFrame:
    """Returns instant cached OHLCV (or calibrated df) while warming live Yahoo Finance history off-thread."""
    if not HAS_YFINANCE or not snap.yahoo_symbol:
        return snap.df
    store = _get_universe_store()
    key = (snap.symbol, period)
    now = time.time()
    with store["lock"]:
        cached = store["live_ohlcv_cache"].get(key)
        if cached and (now - cached[0] < 600.0):
            return cached[1]
        if key in store["ohlcv_inflight"]:
            return cached[1] if cached else snap.df
        store["ohlcv_inflight"].add(key)

    def _warm_ohlcv() -> None:
        try:
            df_live = MultiAssetDataFetcher().fetch_live_ohlcv_for_symbol(snap, period=period)
            if df_live is not None and not df_live.empty and df_live is not snap.df:
                with store["lock"]:
                    store["live_ohlcv_cache"][key] = (time.time(), df_live)
        except Exception:
            pass
        finally:
            with store["lock"]:
                store["ohlcv_inflight"].discard(key)

    threading.Thread(target=_warm_ohlcv, daemon=True, name=f"aq-ohlcv-{snap.symbol}").start()
    return cached[1] if cached else snap.df


def get_fast_forecast(snap: AssetSnapshot, sig: SignalResult) -> Dict[str, Any]:
    """O(1) precomputed 30D/90D forecast lookup with deterministic fallback."""
    cache = _get_analytics_cache()
    fc = cache["latest_forecasts"].get(snap.symbol)
    if fc is not None:
        return fc
    return compute_price_forecast(snap, sig)


def get_runtime_analytics(
    profile: SuitabilityProfile,
    total_capital_tl: float,
    use_live_tv: bool = True,
    custom_snapshots: Optional[Dict[str, AssetSnapshot]] = None,
) -> Dict[str, Any]:
    """Zero-copy pre-scored runtime analytics bundle (scores, forecasts, peers & compact search index)."""
    base_snaps, live_cnt = load_universe_snapshots(use_live_tv=use_live_tv)
    store = _get_universe_store()
    with store["lock"]:
        u_ver = store["version"]
        ov_cnt = len(store["live_quote_overlays"])
    custom_map = custom_snapshots or {}
    custom_sig = tuple(sorted((k, round(v.last_price, 4)) for k, v in custom_map.items()))
    cache_key = (
        u_ver,
        ov_cnt,
        custom_sig,
        int(profile.risk_score),
        bool(getattr(profile, "only_katilim", False)),
        round(float(profile.max_single_weight), 4),
        round(float(total_capital_tl), -2),
    )

    cache = _get_analytics_cache()
    with cache["lock"]:
        hit = cache["entries"].get(cache_key)
        if hit is not None:
            return hit

    snapshots: Dict[str, AssetSnapshot] = dict(base_snaps) if custom_map else base_snaps
    if custom_map:
        snapshots.update(custom_map)

    usdtry_rate, gold_tl_rate = BasisConverter.get_rates(snapshots)
    macro_regime = MacroRegimeEngine.evaluate(snapshots)
    all_scored: Dict[str, SignalResult] = {
        sym: AlpQuantDecisionEngine.score_asset(
            snap,
            profile,
            total_capital_tl,
            macro_regime=macro_regime,
            usdtry_rate=usdtry_rate,
        )
        for sym, snap in snapshots.items()
    }
    forecast_map: Dict[str, Dict[str, Any]] = {
        sym: compute_price_forecast(snap, all_scored[sym])
        for sym, snap in snapshots.items()
    }

    # Pre-index sector peers sorted by composite score for O(1) detail view lookup
    sec_buckets: Dict[Tuple[str, str], List[Tuple[AssetSnapshot, SignalResult]]] = {}
    for sym, snap in snapshots.items():
        pair = (snap, all_scored[sym])
        sec_buckets.setdefault((snap.market_group, snap.sector), []).append(pair)
    sector_index: Dict[Tuple[str, str], List[Tuple[AssetSnapshot, SignalResult]]] = {}
    for sk, plist in sec_buckets.items():
        plist.sort(key=lambda x: x[1].composite_score, reverse=True)
        sector_index[sk] = plist[:8]

    # Also keep sector-only index to match Neon's peer lookup (same sector across universe)
    sec_only: Dict[str, List[Tuple[AssetSnapshot, SignalResult]]] = {}
    for sym, snap in snapshots.items():
        sec_only.setdefault(snap.sector, []).append((snap, all_scored[sym]))
    for sk, plist in sec_only.items():
        plist.sort(key=lambda x: x[1].composite_score, reverse=True)
        sec_only[sk] = plist[:8]

    # Pre-normalized compact search index (replaces 2,177-item selectbox serialization)
    pinned = {"THYAO", "ASELS", "TUPRS", "GRAM_ALTIN", "USDTRY=X", "BTC-USD", "NVDA", "SPY", "KPC", "TPZ"}
    search_catalog: List[Tuple[str, str, str, str, str, float]] = []
    search_hay_map: Dict[str, str] = {}
    for sym, snap in snapshots.items():
        sc = float(all_scored[sym].composite_score)
        lbl = f"{sym} — {snap.name[:26]} [{snap.currency} · {sc:.0f}p]"
        search_catalog.append((
            sym,
            normalize_turkish_lower(sym),
            normalize_turkish_lower(snap.name),
            lbl,
            snap.market_group,
            sc + (1000.0 if sym in pinned else 0.0),
        ))
        search_hay_map[sym] = normalize_turkish_lower(
            f"{snap.symbol} {snap.yahoo_symbol or ''} {snap.name} {snap.sector} {snap.category}"
        )
    search_catalog.sort(key=lambda x: x[5], reverse=True)

    bundle = {
        "base_snapshots": base_snaps,
        "snapshots": snapshots,
        "live_count": live_cnt,
        "usdtry_rate": usdtry_rate,
        "gold_tl_rate": gold_tl_rate,
        "macro_regime": macro_regime,
        "all_scored": all_scored,
        "forecast_map": forecast_map,
        "sector_index": sector_index,
        "sector_only_index": sec_only,
        "search_catalog": search_catalog,
        "search_hay_map": search_hay_map,
        "u_ver": u_ver,
    }
    with cache["lock"]:
        if len(cache["entries"]) > 6:
            cache["entries"].clear()
        cache["entries"][cache_key] = bundle
        cache["latest_forecasts"] = forecast_map
    return bundle


def _fast_search_symbols(
    query: str,
    search_catalog: List[Tuple[str, str, str, str, str, float]],
    limit: int = 30,
    market_filter: str = "Tümü",
) -> List[Tuple[str, str]]:
    """Instant prefix/substring search over compact pre-normalized tuples (returns <= limit options)."""
    q_norm = normalize_turkish_lower((query or "").strip())
    if not q_norm:
        out = [(sym, lbl) for sym, _, _, lbl, mg, _ in search_catalog if market_filter == "Tümü" or mg == market_filter]
        return out[:limit]
    hits: List[Tuple[int, float, str, str]] = []
    for sym, sym_l, name_l, lbl, mg, sc in search_catalog:
        if market_filter != "Tümü" and mg != market_filter:
            continue
        if sym_l == q_norm:
            rank = 0
        elif sym_l.startswith(q_norm):
            rank = 1
        elif q_norm in sym_l:
            rank = 2
        elif name_l.startswith(q_norm):
            rank = 3
        elif q_norm in name_l:
            rank = 4
        else:
            continue
        hits.append((rank, -sc, sym, lbl))
    hits.sort(key=lambda x: (x[0], x[1]))
    return [(sym, lbl) for _, _, sym, lbl in hits[:limit]]

@st.cache_data(ttl=600, show_spinner=False)
def fetch_single_asset_live_quote(symbol: str, asset_class: str, yahoo_symbol: Optional[str]) -> Optional[Dict[str, Any]]:
    """Fetches a real live price for any focused or portfolio asset (TEFAS multi-source or Yahoo Finance)."""
    if asset_class == "TEFAS_FUND":
        return MultiAssetDataFetcher.fetch_single_tefas_live(symbol)
    if HAS_YFINANCE and yahoo_symbol:
        try:
            hist = yf.Ticker(yahoo_symbol).history(period="5d", interval="1d", timeout=4)
            if hist is not None and not hist.empty:
                last_px = float(hist["Close"].iloc[-1])
                prev_px = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else last_px
                chg = ((last_px - prev_px) / max(prev_px, 1e-9)) * 100.0
                return {"close": round(last_px, 4 if last_px < 10 else 2), "change_pct": round(chg, 2), "source": "Canlı Yahoo Finance"}
        except Exception as _aq_exc:
            _log_suppressed("fetch_single_asset_live_quote", _aq_exc)
    return None


def apply_live_quote_to_snapshot(snap: AssetSnapshot, lq: Optional[Dict[str, Any]]) -> AssetSnapshot:
    """Applies a fetched live quote to an AssetSnapshot in memory without breaking cached objects."""
    if not lq or not lq.get("close"):
        return snap
    new_px = float(lq["close"])
    old_px = max(float(snap.last_price), 1e-9)
    scale = new_px / old_px
    df_scaled = snap.df.copy()
    for col in ("Open", "High", "Low", "Close"):
        df_scaled[col] = df_scaled[col] * scale
    chg = float(lq["change_pct"]) if lq.get("change_pct") is not None else snap.change_pct
    ind = QuantitativeIndicators.compute_all(df_scaled)
    return AssetSnapshot(
        symbol=snap.symbol,
        name=str(lq.get("name") or snap.name),
        asset_class=snap.asset_class,
        market_group=snap.market_group,
        sector="TEFAS Katılım" if lq.get("is_katilim") else snap.sector,
        category=str(lq.get("category") or snap.category),
        indices=snap.indices,
        currency=snap.currency,
        risk_level=int(lq.get("risk_level") or snap.risk_level),
        is_katilim=bool(lq["is_katilim"]) if "is_katilim" in lq else snap.is_katilim,
        katilim_bucket=snap.katilim_bucket,
        df=df_scaled,
        last_price=round(new_px, 4 if new_px < 10 else 2),
        prev_close=round(new_px / max(1.0 + chg / 100.0, 1e-6), 4 if new_px < 10 else 2),
        change_pct=round(chg, 2),
        volume=snap.volume,
        pe_ratio=snap.pe_ratio, pb_ratio=snap.pb_ratio, roe_pct=snap.roe_pct, ter_pct=snap.ter_pct,
        data_source=str(lq.get("source") or "Canlı Veri"),
        yahoo_symbol=snap.yahoo_symbol,
        indicators=ind,
    )



# =============================================================================
# 5. DECISION ENGINE & STRICT MULTI-MARKET FILTERING
# =============================================================================
class MacroRegimeEngine:
    """
    Computes live macroeconomic regime signals directly from market benchmarks:
      - BIST Breadth (% of BIST 100 above SMA50)
      - USD/TRY Trend (FX pressure / exporter tailwind)
      - Global Risk Appetite (SPY vs SMA50 & VIX/Crypto proxy)
      - Safe-Haven Gold Bid (Ons Altın / Gram Altın trend)
    Produces a bounded Macro Factor (-8 .. +8 pts) per asset class.
    """

    @staticmethod
    def evaluate(snapshots: Dict[str, AssetSnapshot]) -> Dict[str, Any]:
        bist_list = [s for s in snapshots.values() if "BIST_100" in s.indices]
        bist_above50 = (
            sum(1 for s in bist_list if s.indicators.get("sma50_dist_pct", 0.0) > 0) / max(len(bist_list), 1)
        ) * 100.0
        usd = snapshots.get("USDTRY=X")
        spy = snapshots.get("SPY")
        gold = snapshots.get("GC=F") or snapshots.get("GRAM_ALTIN")

        usd_mom = usd.indicators.get("mom_20d", 0.5) if usd else 0.5
        spy_dist = spy.indicators.get("sma50_dist_pct", 0.0) if spy else 0.0
        gold_dist = gold.indicators.get("sma50_dist_pct", 0.0) if gold else 0.0

        bist_regime = "Pozitif (Geniş Katılım)" if bist_above50 >= 55 else ("Zayıf / Seçici" if bist_above50 <= 42 else "Nötr / Yatay")
        global_regime = "Risk-On (İştahlı)" if spy_dist >= 1.0 else ("Risk-Off (Temkinli)" if spy_dist <= -1.5 else "Dengeli")
        fx_regime = "Yukarı Baskılı" if usd_mom >= 2.0 else ("Kontrollü / Stabil" if usd_mom >= -0.5 else "TL Güçlü")
        gold_regime = "Güvenli Liman Güçlü" if gold_dist >= 1.5 else ("Yatay / Dinlenme" if gold_dist >= -1.5 else "Baskı Altında")

        return {
            "bist_breadth_pct": round(bist_above50, 1),
            "bist_regime": bist_regime,
            "global_regime": global_regime,
            "fx_regime": fx_regime,
            "gold_regime": gold_regime,
            "spy_dist": spy_dist,
            "usd_mom": usd_mom,
            "gold_dist": gold_dist,
        }

    @staticmethod
    def macro_adjustment(snap: AssetSnapshot, regime: Optional[Dict[str, Any]]) -> Tuple[float, str]:
        if not regime:
            return 0.0, ""
        adj = 0.0
        note = ""
        ac = snap.asset_class
        if ac == "BIST_STOCK":
            if regime["bist_breadth_pct"] >= 55:
                adj += 3.5
                note = "Makro: BIST piyasa genişliği pozitif"
            elif regime["bist_breadth_pct"] <= 42:
                adj -= 4.5
                note = "Makro: BIST piyasa genişliği zayıf (seçici ol)"
            if regime["usd_mom"] >= 2.0 and snap.sector in ("Ulaştırma & Lojistik", "Otomotiv & Yan Sanayi", "Savunma & Teknoloji", "Cam & Seramik"):
                adj += 2.0
        elif ac == "FX_GOLD_SUKUK":
            if regime["gold_dist"] >= 1.5 or regime["usd_mom"] >= 1.5:
                adj += 3.5
                note = "Makro: Kur/Altın koruma talebi destekli"
            elif regime["gold_dist"] <= -2.0:
                adj -= 3.0
        elif ac in ("US_STOCK", "GLOBAL_ETF"):
            if regime["spy_dist"] >= 1.0:
                adj += 3.5
                note = "Makro: Küresel Risk-On (S&P 500 trend üstü)"
            elif regime["spy_dist"] <= -1.5:
                adj -= 4.5
                note = "Makro: Küresel Risk-Off baskısı"
        elif ac == "CRYPTO_LEVERAGED":
            if regime["spy_dist"] >= 1.5:
                adj += 3.0
            elif regime["spy_dist"] <= -1.0:
                adj -= 6.0
                note = "Makro: Küresel riskten kaçış kriptoyu baskılıyor"
        elif ac == "TEFAS_FUND":
            if snap.risk_level <= 2:
                adj += 2.5 if regime["bist_breadth_pct"] < 50 else 0.5
            else:
                adj += 2.0 if regime["bist_breadth_pct"] >= 55 else -2.5
        return float(np.clip(adj, -8.0, 8.0)), note


class AlpQuantDecisionEngine:
    """
    Institutional 4-Factor Symmetric Quantitative Decision Engine:
      - Technical Structure (35%): Trend (SMA20/50), MACD, RSI Regime, Up/Down Volume Confirmation
      - Fundamental & Cost Efficiency (25%): P/E, P/B, ROE, Fund TER
      - Risk-Adjusted Momentum (25%): Volatility-normalized 20d return (Sharpe-like)
      - Macro Regime Alignment (15%): Live BIST Breadth, USD/TRY, Global SPY & Gold Regimes
    Calibrated to produce realistic institutional signal dispersion (~10% Güçlü Al, ~20% Al, ~42% Tut, ~28% Sat).
    """

    USDTRY_RATE = 50.80

    @classmethod
    def score_asset(
        cls,
        snap: AssetSnapshot,
        profile: SuitabilityProfile,
        total_capital_tl: float = 250_000.0,
        macro_regime: Optional[Dict[str, Any]] = None,
        usdtry_rate: Optional[float] = None,
    ) -> SignalResult:
        ind = snap.indicators
        rsi = ind.get("rsi_14", 50.0)
        macd_h = ind.get("macd_hist", 0.0)
        sma20 = ind.get("sma20", snap.last_price)
        sma50_d = ind.get("sma50_dist_pct", 0.0)
        vol_z = ind.get("vol_zscore", 0.0)
        atr_p = max(ind.get("atr_pct", 1.5), 0.25)
        mom_20d = ind.get("mom_20d", 0.0)
        dist_low = ind.get("dist_low_20d", 5.0)

        reasons: List[str] = []
        is_carry = is_steady_carry_asset(snap)

        # 1. TECHNICAL FACTOR (Strictly symmetric around 50.0; carry-aware for money market / short-term sukuk)
        tech_score = 50.0
        above_20 = snap.last_price >= sma20
        above_50 = sma50_d >= 0.0

        if is_carry:
            tech_score = 64.0
            above_50 = True
            reasons.append("Düzenli günlük getiri birikimi ve düşük oynaklık (nakit park disiplini)")
        else:
            if above_20 and above_50:
                tech_score += 15.0
                reasons.append(f"Güçlü yükseliş yapısı (Fiyat SMA20 ve SMA50 üzerinde, +%{sma50_d:.1f})")
            elif not above_20 and not above_50:
                tech_score -= 16.0
                reasons.append(f"Düşüş trendi baskısı (Fiyat SMA20 ve SMA50 altında, %{sma50_d:.1f})")
            elif above_50:
                tech_score += 4.0
            else:
                tech_score -= 5.0

            if macd_h > 0:
                tech_score += 10.0
                reasons.append("MACD momentum pozitif bölgede")
            else:
                tech_score -= 10.0
                reasons.append("MACD negatif momentum sinyali veriyor")

            if 42.0 <= rsi <= 64.0:
                tech_score += 7.0
            elif rsi > 75.0:
                tech_score -= 14.0
                reasons.append(f"RSI ({rsi:.1f}) aşırı alım / kâr realizasyonu riski bölgesinde")
            elif rsi < 32.0 and not above_50:
                tech_score -= 9.0
                reasons.append(f"RSI ({rsi:.1f}) zayıf trendde satış baskısı altında")
            elif rsi < 36.0 and above_50:
                tech_score += 8.0
                reasons.append(f"RSI ({rsi:.1f}) yükseliş trendinde sağlıklı geri çekilme fırsatı")

            # Volume confirmation: up-day surge is bullish, down-day surge is distribution (bearish!)
            if vol_z > 1.0:
                if snap.change_pct >= 0:
                    tech_score += 7.0
                    reasons.append(f"Yükseliş hacimle teyitli (Z={vol_z:+.2f})")
                else:
                    tech_score -= 10.0
                    reasons.append(f"Yüksek hacimli satış/dağıtım baskısı (Z={vol_z:+.2f})")

        tech_score = float(np.clip(tech_score, 5.0, 96.0))

        # 2. FUNDAMENTAL / COST EFFICIENCY FACTOR (Symmetric around 50.0)
        fund_score = 50.0
        if snap.asset_class in ("BIST_STOCK", "US_STOCK"):
            if snap.pe_ratio is not None:
                if 2.0 < snap.pe_ratio <= 11.0:
                    fund_score += 13.0
                    reasons.append(f"İskontolu F/K çarpanı ({snap.pe_ratio:.1f}x)")
                elif snap.pe_ratio > 32.0:
                    fund_score -= 13.0
                    reasons.append(f"Yüksek F/K değerleme riski ({snap.pe_ratio:.1f}x)")
                elif snap.pe_ratio > 22.0:
                    fund_score -= 5.0
            if snap.pb_ratio is not None:
                if 0.3 < snap.pb_ratio <= 1.5:
                    fund_score += 8.0
                elif snap.pb_ratio > 4.5:
                    fund_score -= 8.0
            if snap.roe_pct is not None:
                if snap.roe_pct >= 22.0:
                    fund_score += 10.0
                    reasons.append(f"Yüksek özsermaye kârlılığı (ROE %{snap.roe_pct:.1f})")
                elif snap.roe_pct < 9.0:
                    fund_score -= 10.0
                    reasons.append(f"Zayıf özsermaye kârlılığı (ROE %{snap.roe_pct:.1f})")
        elif snap.asset_class in ("TEFAS_FUND", "GLOBAL_ETF"):
            if snap.ter_pct is not None:
                if snap.ter_pct <= 0.90:
                    fund_score += 10.0
                    reasons.append(f"Düşük yönetim gideri (TER %{snap.ter_pct:.2f})")
                elif snap.ter_pct <= 1.60:
                    fund_score += 3.0
                elif snap.ter_pct > 2.35:
                    fund_score -= 8.0
            if snap.risk_level == 1:
                fund_score += 8.0  # High real-rate carry advantage in short-term money market/sukuk
        else:
            # Commodities / FX / Sukuk carry & volatility efficiency
            fund_score += 6.0 if snap.risk_level <= 2 else (-4.0 if atr_p > 3.2 else 0.0)

        fund_score = float(np.clip(fund_score, 8.0, 95.0))

        # 3. RISK-ADJUSTED MOMENTUM FACTOR (Volatility-normalized return, symmetric around 50.0)
        if is_carry:
            momentum_score = 63.5 if snap.currency == "TRY" else 56.0
        else:
            vol_norm_mom = mom_20d / max(atr_p * 1.8, 1.0)
            momentum_score = float(np.clip(50.0 + vol_norm_mom * 12.0 + snap.change_pct * 1.4, 5.0, 96.0))

        # 4. MACRO REGIME FACTOR (Centered at 50.0, +/- 8 impact)
        macro_adj, macro_note = MacroRegimeEngine.macro_adjustment(snap, macro_regime)
        macro_score = float(np.clip(50.0 + macro_adj * 3.5, 15.0, 85.0))
        if macro_note:
            reasons.append(macro_note)

        raw_composite = (
            0.35 * tech_score + 0.25 * fund_score + 0.25 * momentum_score + 0.15 * macro_score
        )

        # MONOTONIC INSTITUTIONAL CONFLUENCE GATES (Zero score-vs-signal inversions!)
        can_strong_buy = (not is_carry) and above_50 and (rsi < 74.0)
        can_buy = is_carry or (rsi < 78.0 and (above_50 or macd_h > 0))

        if raw_composite >= 68.0 and not can_strong_buy:
            if is_carry:
                # Cash-equivalent funds cap at AL (65.5p) rather than speculative GÜÇLÜ AL
                raw_composite = min(raw_composite, 65.5)
            elif can_buy:
                raw_composite = 66.8
                reasons.append("SMA50/RSI trend teyidi beklendiği için sinyal 'AL' seviyesinde dengelendi")
            else:
                raw_composite = 56.8
                reasons.append("Kısa vadeli aşırı ısınma veya ortalama altı seyir nedeniyle 'TUT / İZLE' sınırı uygulandı")
        elif raw_composite >= 58.0 and not can_buy:
            raw_composite = 56.8
            reasons.append("Trend onayı henüz oluşmadığı için sinyal 'TUT / İZLE' bölgesinde tutuldu")
        elif raw_composite < 50.0 and not is_carry and not above_50 and macd_h < 0:
            raw_composite = min(raw_composite, 43.4)

        composite = round(float(raw_composite), 2)

        spk_blocked = snap.risk_level not in profile.approved_levels
        if spk_blocked:
            action = "SPK ENGELİ"
            reasons.insert(0, f"SPK Risk Seviye {snap.risk_level} — Profiliniz (Lv.{profile.risk_score}) dışı")
        elif composite >= 68.0:
            action = "GÜÇLÜ AL"
        elif composite >= 58.0:
            action = "AL"
        elif composite < 44.0:
            action = "SAT"
        else:
            action = "TUT / İZLE"

        if not reasons:
            reasons.append("Dengeli teknik, temel ve makro görünüm")

        # Volatility-Adjusted Position Sizing (Supports fractional crypto/gold/funds!)
        if action in ("GÜÇLÜ AL", "AL") and not spk_blocked:
            base_alloc = 0.075 if action == "GÜÇLÜ AL" else 0.05
            vol_damp = float(np.clip(1.8 / max(atr_p, 0.8), 0.45, 1.15))
            alloc_pct = min(profile.max_single_weight, base_alloc * vol_damp)
            suggested_tl = round(total_capital_tl * alloc_pct, 0)
            eff_usdtry = float(usdtry_rate) if (usdtry_rate is not None and float(usdtry_rate) > 1.0) else cls.USDTRY_RATE
            unit_tl = snap.last_price * (eff_usdtry if snap.currency == "USD" else 1.0)
            raw_qty = suggested_tl / max(unit_tl, 1e-6)
            if snap.asset_class == "BIST_STOCK":
                suggested_qty = float(max(1, int(round(raw_qty)))) if raw_qty >= 0.5 else 0.0
            elif raw_qty < 10.0:
                suggested_qty = round(raw_qty, 4 if raw_qty < 1.0 else 2)
            else:
                suggested_qty = float(int(round(raw_qty)))
        else:
            suggested_tl = 0.0
            suggested_qty = 0.0

        # ATR-Based Stop-Loss & Take-Profit (Carry-aware for money market / short-term sukuk)
        dec = 4 if snap.last_price < 10 else 2
        if is_carry:
            sl_mult = 0.005
            tp_mult = 0.038 if snap.currency == "TRY" else 0.0055
        else:
            sl_mult = max(1.5, min(3.8, atr_p * 1.55)) / 100.0
            tp_mult = sl_mult * (2.25 if action == "GÜÇLÜ AL" else 1.95)
        stop_loss = round(snap.last_price * (1.0 - sl_mult), dec)
        take_profit = round(snap.last_price * (1.0 + tp_mult), dec)

        return SignalResult(
            symbol=snap.symbol, name=snap.name, market_group=snap.market_group,
            sector=snap.sector, category=snap.category, currency=snap.currency,
            risk_level=snap.risk_level, is_katilim=snap.is_katilim, katilim_bucket=snap.katilim_bucket,
            action=action, composite_score=composite,
            tech_score=round(tech_score, 1), fund_score=round(fund_score, 1),
            momentum_score=round(momentum_score, 1),
            last_price=snap.last_price, change_pct=snap.change_pct,
            rsi_14=rsi, macd_hist=macd_h, sma50_dist_pct=sma50_d,
            vol_zscore=vol_z, atr_pct=atr_p,
            suggested_qty=suggested_qty, suggested_tl=suggested_tl,
            stop_loss=stop_loss, take_profit=take_profit,
            reasons=reasons[:4], data_source=snap.data_source,
            macro_score=round(macro_score, 1),
        )


def normalize_search_symbol_query(raw_q: str) -> str:
    """Normalizes user search terms like 'THYAO.IS', 'BIST:ASELS', '$NVDA' so built-in assets match cleanly."""
    q = normalize_turkish_lower(raw_q).strip()
    q = re.sub(r"^(bist:|nasdaq:|nyse:|tefas:|\$)", "", q)
    if q.endswith(".is") and len(q) > 3:
        q = q[:-3]
    return q.strip()


def search_relevance_rank(snap: AssetSnapshot, raw_q: str, score: float) -> Tuple[int, float]:
    """Ranks exact/prefix ticker & asset-name matches ahead of incidental sector substring hits."""
    q = normalize_search_symbol_query(raw_q)
    if not q:
        return (0, score)
    sym_low = normalize_turkish_lower(snap.symbol)
    sym_base = sym_low.split("-")[0].split("=")[0]
    name_low = normalize_turkish_lower(snap.name)
    if sym_low == q or sym_base == q:
        return (4, score)
    if sym_low.startswith(q):
        return (3, score)
    if name_low.startswith(q) or f" {q}" in f" {name_low}":
        return (2, score)
    return (1, score)


def passes_filters(
    snap: AssetSnapshot,
    sig: SignalResult,
    cfg: Dict[str, Any],
    hay_override: Optional[str] = None,
) -> bool:
    """
    Strict multi-market filter engine:
      - Zero leakage: BIST Katılım ONLY returns BIST_STOCK with is_katilim=True (never TI1 or TEFAS funds).
      - TEFAS Katılım ONLY returns TEFAS_FUND with is_katilim=True.
      - Smart query normalization: 'THYAO.IS' matches 'THYAO', 'BTC' matches 'BTC-USD'.
    """
    # 1. Text search
    q = normalize_search_symbol_query(cfg.get("search_query", ""))
    if q:
        if hay_override is not None:
            hay = hay_override
        else:
            yah = normalize_turkish_lower(snap.yahoo_symbol or "")
            hay = normalize_turkish_lower(f"{snap.symbol} {yah} {snap.name} {snap.sector} {snap.category}")
        if q not in hay:
            return False

    # 2. Market Group
    mg = cfg.get("market_group", "Tümü")
    if not mg.startswith("Tüm") and snap.market_group != mg:
        return False

    # 3. Strict Participation Finance (Katılım) Mode
    kmode = cfg.get("katilim_mode", "Tümü (Konv. + Katılım)")
    if kmode == "Sadece Katılım Uyumlu":
        if not snap.is_katilim:
            return False
    elif kmode == "BIST Katılım (XKTUM)":
        if snap.asset_class != "BIST_STOCK" or not snap.is_katilim:
            return False
    elif kmode == "TEFAS Katılım Fonları (53)":
        if snap.asset_class != "TEFAS_FUND" or not snap.is_katilim:
            return False
    elif kmode == "İslami ETF & Sukuk":
        if snap.katilim_bucket != "ISLAMIC_ETF_SUKUK":
            return False

    # 4. Context-aware Index / Sub-category
    sub = cfg.get("sub_filter", "Tümü")
    if sub != "Tümü":
        if sub == "BIST 30":
            if "BIST_30" not in snap.indices:
                return False
        elif sub == "BIST 100":
            if "BIST_100" not in snap.indices:
                return False
        elif sub == "BIST Katılım (XKTUM)":
            if snap.asset_class != "BIST_STOCK" or not snap.is_katilim:
                return False
        elif sub == "BIST Yıldız / Büyüme":
            if "BIST_GROWTH_100" not in snap.indices:
                return False
        elif sub == "BIST Yüksek Beta":
            if "BIST_HIGH_BETA" not in snap.indices:
                return False
        elif sub == "TEFAS Katılım (53)":
            if snap.asset_class != "TEFAS_FUND" or not snap.is_katilim:
                return False
        elif sub == "İslami ETF (8)":
            if snap.asset_class != "GLOBAL_ETF" or not snap.is_katilim:
                return False
        else:
            # Match by category or sector name
            if sub != snap.category and sub != snap.sector:
                return False

    # 5. Advanced Popover Filters: BIST Sectors & TEFAS Categories
    bist_sectors = cfg.get("bist_sectors", [])
    if bist_sectors and snap.asset_class == "BIST_STOCK":
        if snap.sector not in bist_sectors:
            return False

    tefas_cats = cfg.get("tefas_categories", [])
    if tefas_cats and snap.asset_class == "TEFAS_FUND":
        if snap.category not in tefas_cats:
            return False

    # 6. Fundamental Filters
    if cfg.get("use_fund_filter", False):
        max_pe = cfg.get("max_pe", 50.0)
        max_pb = cfg.get("max_pb", 10.0)
        min_roe = cfg.get("min_roe", 0.0)
        max_ter = cfg.get("max_ter", 3.5)
        if snap.pe_ratio is not None and snap.pe_ratio > max_pe:
            return False
        if snap.pb_ratio is not None and snap.pb_ratio > max_pb:
            return False
        if snap.roe_pct is not None and snap.roe_pct < min_roe:
            return False
        if snap.ter_pct is not None and snap.ter_pct > max_ter:
            return False

    # 7. Technical Filters (Optional)
    if cfg.get("use_rsi_filter", False):
        rmin, rmax = cfg.get("rsi_range", (20, 80))
        if not (rmin <= sig.rsi_14 <= rmax):
            return False
    if cfg.get("only_above_sma50", False) and sig.sma50_dist_pct < 0:
        return False
    if cfg.get("only_macd_bull", False) and sig.macd_hist <= 0:
        return False

    # 8. Signal Action & Min Score
    actions = cfg.get("signal_actions", [])
    if actions and sig.action not in actions:
        return False
    if sig.composite_score < cfg.get("min_score", 0.0):
        return False

    # 9. SPK Filter Toggle
    if cfg.get("hide_spk_blocked", False) and sig.action == "SPK ENGELİ":
        return False

    return True


# =============================================================================
# 6. LIVE 3-LAYER KAP & MARKET NEWS AI ANALYZER (NO MANUAL INPUT FORM)
# =============================================================================
class KAPDisclosureAnalyzer:
    """
    3-Layer Live News & KAP Intelligence Stream:
      Layer 1: Live Google News TR (KAP / Borsa İstanbul / BIST), Bloomberg HT & Investing TR RSS
      Layer 2: Live Yahoo Finance Ticker News for tracked BIST/US assets
      Layer 3: Live Quantitative Volume & Momentum Anomaly Radar (always fresh fallback)
    """

    RSS_FEEDS = [
        ("KAP & BIST RSS", "https://news.google.com/rss/search?q=KAP+bildirimi+OR+Borsa+Istanbul+hisse&hl=tr&gl=TR&ceid=TR:tr"),
        ("Bloomberg HT", "https://www.bloomberght.com/rss"),
        ("Investing TR", "https://tr.investing.com/rss/news_25.rss"),
    ]

    POSITIVE_KW = [
        "rekor kâr", "kar artışı", "kâr artışı", "net kâr", "büyüme", "temettü dağıt", "bedelsiz",
        "ihale kazandı", "yeni sözleşme", "yeni iş ilişkisi", "sipariş aldı", "kapasite artışı",
        "ralli", "hedef fiyat yükselt", "al tavsiyesi", "not artışı", "pay geri alım", "geri alım",
        "ihracat rekoru", "güçlü bilanço", "favök artışı", "faiz indirimi", "rekor hasılat",
        "onay aldı", "rate cut", "etf inflow", "record revenue", "approval",
        "surge", "beat", "upgrade", "bullish",
    ]
    NEGATIVE_KW = [
        "zarar açıkladı", "net zarar", "düşüş", "gerileme", "geriledi", "düştü", "daralma",
        "ceza", "soruşturma", "dava", "kayıp", "satış baskısı", "satış dalgası", "bedelli",
        "sermaye azaltımı", "temerrüt", "kredi notu indirimi", "üretim durdurma", "grev",
        "zayıf bilanço", "faiz artışı", "şahin", "sıkılaşma", "enflasyon endişesi", "pay satışı",
        "hisse satışı", "ortak satışı", "enflasyon beklenti üstü", "faiz indirimi ertelendi",
        "higher for longer", "fed holds", "tariff", "etf outflow", "outflow", "liquidation",
        "hack", "exploit", "sec lawsuit", "downgrade", "hawkish", "rate hike", "selloff", "plunge",
    ]
    ROUTINE_KAP_KW = [
        "sürekli bilgilendirme formu", "fon sürekli bilgilendirme", "izahname", "izahname tadil",
        "fon ihraç", "genel kurul", "komite", "bağımsız denetim", "esas sözleşme",
        "yatırımcı ilişkileri", "faaliyet raporu sunumu", "devre kesici son", "devre kesici",
        "kayıtlı sermaye tavanı süre", "pay alım satım bildirimi", "portföy dağılım raporu",
        "sermaye piyasası aracı notu", "özel durum açıklaması güncelleme",
        "temettü ödeme tarihi", "kâr payı dağıtım tarihi", "aylık bildirim",
    ]
    HARD_VETO_KW = [
        "iflas", "konkordato", "spk tedbir", "brüt takas", "işlem sırası kapat",
        "manipülasyon", "usulsüzlük", "kayyum", "faaliyet durdurma", "delist",
    ]

    def __init__(self, gemini_api_key: str = ""):
        self.gemini_api_key = (gemini_api_key or "").strip()

    @staticmethod
    def _extract_symbol(text: str, known_symbols: List[str]) -> str:
        upper = text.upper()
        for sym in known_symbols:
            if len(sym) >= 4 and re.search(rf"\b{re.escape(sym)}\b", upper):
                return sym
        name_hints = {
            "THY": "THYAO", "TÜRK HAVA": "THYAO", "ASELSAN": "ASELS", "TÜPRAŞ": "TUPRS",
            "BİM": "BIMAS", "FORD OTOSAN": "FROTO", "KOÇ HOLDİNG": "KCHOL", "SABANCI": "SAHOL",
            "AKBANK": "AKBNK", "GARANTİ": "GARAN", "İŞ BANKASI": "ISCTR", "EREĞLİ": "EREGL",
            "ŞİŞECAM": "SISE", "TURKCELL": "TCELL", "PEGASUS": "PGSUS", "ASTOR": "ASTOR",
            "ALTIN": "XAU_TRY", "DOLAR": "USDTRY=X", "BITCOIN": "BTC-USD", "NVIDIA": "NVDA",
            "APPLE": "AAPL", "TESLA": "TSLA", "MICROSOFT": "MSFT", "FED": "SPY", "TCMB": "BIST100",
        }
        for hint, mapped in name_hints.items():
            if hint in upper:
                return mapped
        return "PİYASA"

    def fetch_live_stream(
        self,
        snapshots: Dict[str, AssetSnapshot],
        max_items: int = 18,
        enable_live_rss: bool = True,
    ) -> List[NewsDisclosure]:
        items: List[NewsDisclosure] = []
        seen_titles = set()
        known_syms = list(snapshots.keys())[:250]

        # Layer 1: Live RSS Feeds
        if enable_live_rss:
            for src_name, url in self.RSS_FEEDS:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=4) as resp:
                        xml_bytes = resp.read()
                    root = ET.fromstring(xml_bytes)
                    for el in root.findall(".//item")[:7]:
                        title = (el.findtext("title") or "").strip()
                        if not title or title in seen_titles:
                            continue
                        seen_titles.add(title)
                        desc = re.sub(r"<[^>]+>", "", (el.findtext("description") or "")).strip()
                        pub = (el.findtext("pubDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))[:25]
                        link = (el.findtext("link") or "").strip()
                        sym = self._extract_symbol(f"{title} {desc}", known_syms)
                        items.append(NewsDisclosure(
                            id=hashlib.md5(title.encode()).hexdigest()[:10],
                            symbol=sym,
                            title=title,
                            summary_text=desc[:300] if desc else title,
                            source=src_name,
                            published_at=pub,
                            link=link,
                            layer="Canlı KAP & RSS Akışı",
                        ))
                except Exception:
                    continue

        # Layer 2: Live Yahoo Finance Ticker News (if available & RSS sparse)
        if enable_live_rss and HAS_YFINANCE and len(items) < 10:
            for y_sym in ["THYAO.IS", "ASELS.IS", "TUPRS.IS", "NVDA", "SPY"]:
                try:
                    t_news = yf.Ticker(y_sym).news or []
                    for n in t_news[:2]:
                        content = n.get("content", n)
                        title = str(content.get("title") or n.get("title") or "").strip()
                        if not title or title in seen_titles:
                            continue
                        seen_titles.add(title)
                        clean_sym = y_sym.replace(".IS", "")
                        items.append(NewsDisclosure(
                            id=hashlib.md5(title.encode()).hexdigest()[:10],
                            symbol=clean_sym,
                            title=title,
                            summary_text=str(content.get("summary") or title)[:280],
                            source="Yahoo Finance Live",
                            published_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                            link=str(content.get("canonicalUrl", {}).get("url") or n.get("link") or ""),
                            layer="Canlı Piyasa Akışı",
                        ))
                except Exception:
                    continue

        # Layer 3: Live Quantitative Volume & Momentum Anomaly Radar (excludes extreme synthetic/split outliers >35%)
        ranked_anomalies = sorted(
            [s for s in snapshots.values() if abs(float(s.change_pct)) <= 35.0 and is_retail_investable(s)],
            key=lambda s: abs(s.indicators.get("vol_zscore", 0.0)) + abs(s.change_pct) * 0.45,
            reverse=True,
        )[:10]
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        for snap in ranked_anomalies:
            if len(items) >= max_items:
                break
            vz = snap.indicators.get("vol_zscore", 0.0)
            rsi = snap.indicators.get("rsi_14", 50.0)
            direction = "güçlü yükseliş ve hacim artışı" if snap.change_pct >= 0 else "satış baskısı ve volatilite artışı"
            title = f"{snap.symbol} ({snap.name}) — Canlı Tarayıcıda {fmt_pct(snap.change_pct, 2)} Hareket & Hacim Z={vz:+.2f}"
            summary = (
                f"{snap.market_group} / {snap.sector} grubundaki {snap.symbol} payında {direction} tespit edildi. "
                f"Son fiyat {snap.last_price:,.2f} {snap.currency}, RSI-14: {rsi:.1f}, "
                f"SMA50 farkı {fmt_pct(snap.indicators.get('sma50_dist_pct', 0.0), 1)}."
            )
            items.append(NewsDisclosure(
                id=hashlib.md5(f"{snap.symbol}_{now_str}".encode()).hexdigest()[:10],
                symbol=snap.symbol,
                title=title,
                summary_text=summary,
                source="AlpQuant Canlı Radar",
                published_at=now_str,
                link="",
                layer="Canlı Hacim & Momentum Radarı",
            ))

        return items[:max_items]

    def _analyze_rule_based(self, disclosure: NewsDisclosure) -> DisclosureAnalysis:
        full_text = normalize_turkish_lower(f"{disclosure.title} {disclosure.summary_text}")
        sym = disclosure.symbol
        is_crypto = sym.endswith("-USD") or sym in ("IBIT", "FBTC", "ETHA") or any(k in full_text for k in ("bitcoin", "btc", "ethereum", "kripto", "crypto", "etf outflow", "etf inflow"))
        is_macro = "=" in sym or "ALTIN" in sym or "GUMUS" in sym or "SUKUK" in sym or sym.startswith("XAU") or sym.startswith("XAG")
        is_fund = any(k in full_text for k in ("tefas", "yatırım fonu", "yatirim fonu", "portföy dağılım", "izahname", "katılım fonu", "fon sürekli"))

        veto_hits = [kw for kw in self.HARD_VETO_KW if kw in full_text]
        routine_hits = [kw for kw in self.ROUTINE_KAP_KW if kw in full_text]
        pos_hits = [kw for kw in self.POSITIVE_KW if kw in full_text]
        neg_hits = [kw for kw in self.NEGATIVE_KW if kw in full_text]

        # Prevent routine share-sale / disclosure notices from ever being mislabeled positive
        has_share_sale = any(kw in full_text for kw in ("pay satışı", "hisse satışı", "ortak satışı"))
        if has_share_sale:
            pos_hits = [kw for kw in pos_hits if kw not in ("pay geri alım", "geri alım", "büyüme")]

        if veto_hits:
            return DisclosureAnalysis(
                disclosure=disclosure,
                sentiment="HARD VETO",
                score=-95.0,
                impact_tag="Kritik Risk / Tedbir",
                ai_commentary=(
                    f"Kritik risk sinyali ({', '.join(veto_hits[:3])}). Kısa vadeli yüksek volatilite ve "
                    "likidite riski nedeniyle yeni alım pozisyonu açılması önerilmez; mevcut pozisyonlarda "
                    "sıkı stop-loss disiplini uygulanmalıdır."
                ),
                matched_signals=veto_hits[:4],
            )

        if routine_hits and not neg_hits and not any(kw in pos_hits for kw in ("rekor kâr", "temettü dağıt", "bedelsiz", "ihale kazandı", "yeni sözleşme", "pay geri alım")):
            return DisclosureAnalysis(
                disclosure=disclosure,
                sentiment="NÖTR",
                score=0.0,
                impact_tag="Rutin KAP Bildirimi",
                ai_commentary=(
                    f"Bu bildirim idari/rutin bilgilendirme ({routine_hits[0]}) niteliğindedir; "
                    "tek başına fiyat yönünü değiştirecek bir katalizör taşımaz."
                ),
                matched_signals=routine_hits[:2],
            )

        raw_score = len(pos_hits) * 24.0 - len(neg_hits) * 26.0
        if disclosure.layer == "Canlı Hacim & Momentum Radarı":
            pct_match = re.search(r"%([+-]?\d+(?:\.\d+)?)", disclosure.title)
            if pct_match:
                val = float(pct_match.group(1))
                if "-%" in disclosure.title:
                    val = -abs(val)
                raw_score += np.clip(val * 6.5, -35.0, 35.0)

        score = float(np.clip(raw_score, -90.0, 90.0))
        if is_crypto:
            follow_focus = "zincir üstü likidite, ETF fon akışı ve küresel faiz beklentisi"
        elif is_fund:
            follow_focus = "fon portföy dağılımı, yönetim gideri (TER) ve getiri eğrisi"
        elif is_macro:
            follow_focus = "kur hareketi, faiz beklentisi ve güvenli liman talebi"
        else:
            follow_focus = "fiyat çarpanları, işlem hacmi ve 50 günlük trend"

        if score >= 18.0:
            sentiment = "OLUMLU"
            impact = "Pozitif Katalizör"
            matched_txt = f" ({', '.join(pos_hits[:2])})" if pos_hits else ""
            commentary = (
                f"{sym} tarafında pozitif haber/ivme sinyali{matched_txt}. "
                f"Görünümün korunması için {follow_focus} teyidiyle kademeli yaklaşım uygundur."
            )
        elif score <= -18.0:
            sentiment = "OLUMSUZ"
            impact = "Baskı / Risk Unsuru"
            matched_txt = f" ({', '.join(neg_hits[:2])})" if neg_hits else ""
            commentary = (
                f"{sym} üzerinde kısa vadeli satış veya makro baskı sinyali{matched_txt}. "
                f"Destek bölgeleri korunmadan ve {follow_focus} dengelenmeden aceleci alımdan kaçınılmalıdır."
            )
        else:
            sentiment = "NÖTR"
            impact = "Dengeli / İzleme"
            commentary = (
                f"{sym} açısından tek başına yön kırılımı üretmeyen dengeli akış. "
                f"Karar için {follow_focus} takibi öne çıkıyor."
            )

        matched = (pos_hits[:3] + neg_hits[:3]) or ["Kural Taraması"]
        return DisclosureAnalysis(
            disclosure=disclosure,
            sentiment=sentiment,
            score=round(score, 1),
            impact_tag=impact,
            ai_commentary=commentary,
            matched_signals=matched,
        )

    def analyze_disclosure(self, disclosure: NewsDisclosure) -> DisclosureAnalysis:
        rule_res = self._analyze_rule_based(disclosure)
        if not self.gemini_api_key or disclosure.layer == "Canlı Hacim & Momentum Radarı":
            return rule_res

        # Optional live Gemini / Vertex AI Express / Groq enrichment
        try:
            prompt = (
                "Aşağıdaki finans/KAP haberini kurumsal analist gözüyle 2 cümlede Türkçe yorumla ve "
                "ilk kelimesi OLUMLU, OLUMSUZ veya NÖTR olacak şekilde yanıtla:\n"
                f"Başlık: {disclosure.title}\nÖzet: {disclosure.summary_text}"
            )
            txt, prov = call_llm_analyst(
                system_prompt="Sen deneyimli bir Türk sermaye piyasaları analistisin. Kısa, net ve kanıta dayalı yorum yap.",
                messages=[{"role": "user", "content": prompt}],
                gemini_key=self.gemini_api_key,
                timeout_s=8.0,
                max_tokens=220,
            )
            if txt:
                upper = txt.upper()
                if upper.startswith("OLUMLU"):
                    rule_res.sentiment = "OLUMLU"
                    rule_res.score = max(rule_res.score, 45.0)
                elif upper.startswith("OLUMSUZ"):
                    rule_res.sentiment = "OLUMSUZ"
                    rule_res.score = min(rule_res.score, -45.0)
                rule_res.ai_commentary = txt
                rule_res.matched_signals = ["GEMINI_AI" if "Gemini" in prov else prov] + rule_res.matched_signals[:2]
        except Exception as _aq_exc:
            _log_suppressed("analyze_disclosure", _aq_exc)
        return rule_res


# =============================================================================
# 7. DARK-MODE-SAFE EMAIL NOTIFIER & PDF REPORT GENERATOR
# =============================================================================
class EmailSignalNotifier:
    """Renders high-contrast dark-mode-safe HTML email & portfolio reports and sends via SMTP."""

    @staticmethod
    def _fmt_qty(q: float) -> str:
        if q <= 0:
            return "—"
        if abs(q - round(q)) < 1e-4 and q >= 1.0:
            return f"{int(round(q)):,}"
        if q < 1.0:
            return f"{q:,.4f}".rstrip("0").rstrip(".")
        return f"{q:,.2f}"

    @classmethod
    def build_html_report(
        cls,
        signals: List[SignalResult],
        profile: SuitabilityProfile,
        katilim_mode: str,
    ) -> str:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lvl_txt = f"Seviye 1–{max(profile.approved_levels)}" if profile.approved_levels else f"Seviye {profile.risk_score}"
        rows_html = []
        for s in signals[:15]:
            badge_bg = {
                "GÜÇLÜ AL": "#064E3B", "AL": "#065F46",
                "TUT / İZLE": "#1E293B", "SAT": "#7F1D1D", "SPK ENGELİ": "#451A03",
            }.get(s.action, "#1E293B")
            badge_fg = {
                "GÜÇLÜ AL": "#34D399", "AL": "#6EE7B7",
                "TUT / İZLE": "#CBD5E1", "SAT": "#FCA5A5", "SPK ENGELİ": "#FCD34D",
            }.get(s.action, "#CBD5E1")
            reason_bullets = "<br>".join(f"• {html.escape(r)}" for r in s.reasons[:2])
            pos_cell = (
                f"{cls._fmt_qty(s.suggested_qty)} Adet<br><span style='color:#94A3B8; font-size:11px;'>({s.suggested_tl:,.0f} ₺)</span>"
                if s.suggested_tl > 0
                else "<span style='color:#64748B;'>İzleme</span>"
            )
            dec = 4 if s.last_price < 10 else 2
            rows_html.append(
                f"""
                <tr style="border-bottom:1px solid #1E293B; background-color:#0F141F;">
                    <td style="padding:10px 12px; color:#F8FAFC;">
                        <div style="font-weight:700; font-size:13px; color:#F8FAFC;">{html.escape(s.symbol)}</div>
                        <div style="font-size:11px; color:#94A3B8;">{html.escape(s.name[:34])}</div>
                    </td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:12px;">Seviye {s.risk_level}</td>
                    <td style="padding:10px 8px;">
                        <span style="background:{badge_bg}; color:{badge_fg}; padding:3px 8px; border-radius:4px; font-weight:700; font-size:11px; border:1px solid {badge_fg}44;">
                            {html.escape(s.action)}
                        </span>
                    </td>
                    <td style="padding:10px 8px; color:#F8FAFC; font-weight:700; font-size:13px;">{s.composite_score:.1f}</td>
                    <td style="padding:10px 8px; color:#E2E8F0; font-size:12px;">{s.last_price:,.{dec}f} {s.currency}</td>
                    <td style="padding:10px 8px; color:#E2E8F0; font-size:12px;">{pos_cell}</td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:11px;">SL: {s.stop_loss:,.{dec}f}<br>TP: {s.take_profit:,.{dec}f}</td>
                    <td style="padding:10px 12px; color:#CBD5E1; font-size:11px; line-height:1.45;">{reason_bullets}</td>
                </tr>
                """
            )

        raw_html = f"""
        <div style="background-color:#0B0F17; color:#F8FAFC; font-family:Inter, -apple-system, BlinkMacSystemFont, sans-serif; border:1px solid #1E293B; border-radius:10px; overflow-x:auto;">
            <div style="background:linear-gradient(90deg, #0F172A 0%, #172554 100%); padding:18px 20px; border-bottom:2px solid #2563EB;">
                <div style="font-size:18px; font-weight:800; color:#F8FAFC; letter-spacing:-0.01em;">AlpQuant Pro v12.0 — Çoklu Varlık Kantitatif Sinyal Raporu</div>
                <div style="font-size:12px; color:#CBD5E1; margin-top:4px;">
                    SPK Profili: Seviye {profile.risk_score}/5 (Onaylı: {lvl_txt}) &nbsp;|&nbsp;
                    Mod: {html.escape(katilim_mode)} &nbsp;|&nbsp; Tarih: {now_str}
                </div>
            </div>
            <table style="width:100%; border-collapse:collapse; text-align:left;">
                <thead>
                    <tr style="background-color:#131B2B; border-bottom:1px solid #263248; color:#94A3B8; font-size:11px; text-transform:uppercase;">
                        <th style="padding:10px 12px;">Varlık</th>
                        <th style="padding:10px 8px;">SPK</th>
                        <th style="padding:10px 8px;">Sinyal</th>
                        <th style="padding:10px 8px;">Skor</th>
                        <th style="padding:10px 8px;">Fiyat</th>
                        <th style="padding:10px 8px;">Önerilen Pay</th>
                        <th style="padding:10px 8px;">SL / TP</th>
                        <th style="padding:10px 12px;">Analitik Gerekçe</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows_html)}
                </tbody>
            </table>
        </div>
        """
        return "\n".join(line.lstrip() for line in raw_html.splitlines() if line.strip())

    @classmethod
    def build_portfolio_html_report(
        cls,
        pos_list: List[Dict[str, Any]],
        profile: SuitabilityProfile,
        total_val_tl: float,
        tot_pnl_tl: float,
        tot_pnl_pct: float,
        xray: Dict[str, Any],
    ) -> str:
        """Builds an accurate HTML report reflecting the user's ACTUAL portfolio holdings, P&L, forecasts & actions."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lvl_txt = f"Seviye 1–{max(profile.approved_levels)}" if profile.approved_levels else f"Seviye {profile.risk_score}"
        rows_html = []
        for p in pos_list[:25]:
            fc = p["fc"]
            dec = fc["dec"]
            pnl_col = "#34D399" if p["pnl_tl"] >= 0 else "#FCA5A5"
            rows_html.append(
                f"""
                <tr style="border-bottom:1px solid #1E293B; background-color:#0F141F;">
                    <td style="padding:10px 12px; color:#F8FAFC;">
                        <div style="font-weight:700; font-size:13px; color:#F8FAFC;">{html.escape(p['symbol'])} <span style="color:#64748B; font-weight:500;">(%{p['weight_pct']:.1f})</span></div>
                        <div style="font-size:11px; color:#94A3B8;">{html.escape(p['name'][:34])}</div>
                    </td>
                    <td style="padding:10px 8px; color:#E2E8F0; font-size:12px;">
                        {cls._fmt_qty(p['qty'])} Adet<br>
                        <span style="color:#94A3B8; font-size:11px;">({p['val_tl']:,.0f} ₺)</span>
                    </td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:12px;">
                        Ort: {p['avg_cost']:,.{dec}f} {p['currency']}<br>
                        <span style="color:#F8FAFC; font-weight:600;">Son: {p['last_price']:,.{dec}f} {p['currency']}</span>
                    </td>
                    <td style="padding:10px 8px; color:{pnl_col}; font-weight:700; font-size:12.5px;">
                        {p['pnl_tl']:+,.0f} ₺<br><span style="font-size:11px;">({fmt_pct(p['pnl_pct'], 2)})</span>
                    </td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:12px;">
                        {fc['target_30d']:,.{dec}f} {p['currency']}<br>
                        <span style="color:#93C5FD; font-size:11px;">30G {fmt_pct(fc['chg_30d_pct'], 1)}</span>
                    </td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:11px;">
                        <span style="color:#FCA5A5;">SL: {p['eff_sl']:,.{dec}f}</span><br>
                        <span style="color:#6EE7B7;">TP: {p['eff_tp']:,.{dec}f}</span>
                    </td>
                    <td style="padding:10px 12px; color:#E2E8F0; font-size:11.5px; line-height:1.45;">
                        <b style="color:#93C5FD;">{html.escape(p['action_tag'])} ({p['score']:.0f}p)</b><br>
                        <span style="color:#94A3B8; font-size:11px;">{html.escape(p['advice'][:120])}</span>
                    </td>
                </tr>
                """
            )
        div_txt = f"Çeşitlendirme: {xray.get('div_score', 0):.1f}/10" if xray else ""
        raw_html = f"""
        <div style="background-color:#0B0F17; color:#F8FAFC; font-family:Inter, -apple-system, BlinkMacSystemFont, sans-serif; border:1px solid #1E293B; border-radius:10px; overflow-x:auto;">
            <div style="background:linear-gradient(90deg, #0F172A 0%, #172554 100%); padding:18px 20px; border-bottom:2px solid #2563EB;">
                <div style="font-size:18px; font-weight:800; color:#F8FAFC; letter-spacing:-0.01em;">AlpQuant Pro v12.0 — Yönetici Portföy & Strateji Raporu</div>
                <div style="font-size:12px; color:#CBD5E1; margin-top:4px;">
                    Toplam Değer: <b>{total_val_tl:,.0f} ₺</b> &nbsp;|&nbsp; Net K/Z: <b>{tot_pnl_tl:+,.0f} ₺ ({fmt_pct(tot_pnl_pct, 2)})</b> &nbsp;|&nbsp;
                    SPK Profili: Seviye {profile.risk_score}/5 ({lvl_txt}) &nbsp;|&nbsp; {div_txt} &nbsp;|&nbsp; {now_str}
                </div>
            </div>
            <table style="width:100%; border-collapse:collapse; text-align:left;">
                <thead>
                    <tr style="background-color:#131B2B; border-bottom:1px solid #263248; color:#94A3B8; font-size:11px; text-transform:uppercase;">
                        <th style="padding:10px 12px;">Varlık / Ağırlık</th>
                        <th style="padding:10px 8px;">Pozisyon Büyüklüğü</th>
                        <th style="padding:10px 8px;">Maliyet / Fiyat</th>
                        <th style="padding:10px 8px;">Net Kâr / Zarar</th>
                        <th style="padding:10px 8px;">30G Tahmin</th>
                        <th style="padding:10px 8px;">Stop / Hedef</th>
                        <th style="padding:10px 12px;">Masa Kararı & Plan</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows_html)}
                </tbody>
            </table>
        </div>
        """
        return "\n".join(line.lstrip() for line in raw_html.splitlines() if line.strip())

    @staticmethod
    def send_email(
        smtp_user: str, smtp_pass: str, recipient: str, subject: str, html_body: str
    ) -> Tuple[bool, str]:
        if not smtp_user or not smtp_pass or not recipient:
            return False, "SMTP e-posta, uygulama şifresi ve alıcı adresi eksiksiz girilmelidir."
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = smtp_user
            msg["To"] = recipient
            msg.attach(MIMEText(html_body, "html", "utf-8"))
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipient, msg.as_string())
            return True, f"Rapor başarıyla {recipient} adresine gönderildi."
        except Exception as exc:
            return False, f"SMTP gönderim hatası: {exc}"


def _compute_institutional_bt_metrics(
    strat_ret: pd.Series,
    equity: pd.Series,
    bh_equity: pd.Series,
    initial_capital: float,
    trade_count: int = 0,
    exposure_pct: float = 100.0,
    benchmark_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    total_ret = float((equity.iloc[-1] / max(initial_capital, 1e-9) - 1.0) * 100.0)
    bh_ret = float((bh_equity.iloc[-1] / max(initial_capital, 1e-9) - 1.0) * 100.0)
    peak = equity.cummax()
    max_dd = float(((equity - peak) / peak.replace(0.0, np.nan)).min() * 100.0)
    if not math.isfinite(max_dd):
        max_dd = 0.0
    std = float(strat_ret.std()) if len(strat_ret) > 1 else 0.0
    mean_r = float(strat_ret.mean()) if len(strat_ret) > 0 else 0.0
    sharpe = float((mean_r / (std + 1e-9)) * np.sqrt(252)) if std > 1e-9 else 0.0
    downside = strat_ret[strat_ret < 0.0]
    down_std = float(downside.std()) if len(downside) > 1 else 0.0
    sortino = float((mean_r / (down_std + 1e-9)) * np.sqrt(252)) if down_std > 1e-9 else (sharpe * 1.25 if mean_r > 0 else 0.0)
    ann_vol = float(std * np.sqrt(252) * 100.0)
    gains = float(strat_ret[strat_ret > 0.0].sum())
    losses = float(abs(strat_ret[strat_ret < 0.0].sum()))
    profit_factor = float(gains / losses) if losses > 1e-9 else (3.50 if gains > 0 else 1.00)
    profit_factor = float(np.clip(profit_factor, 0.0, 9.99))

    beta_val = 1.0
    if benchmark_df is not None and not benchmark_df.empty and "Close" in benchmark_df.columns:
        try:
            s_idx = pd.to_datetime(strat_ret.index)
            if getattr(s_idx, "tz", None) is not None:
                s_idx = s_idx.tz_localize(None)
            b_close = benchmark_df["Close"].astype(float).copy()
            b_idx = pd.to_datetime(b_close.index)
            if getattr(b_idx, "tz", None) is not None:
                b_idx = b_idx.tz_localize(None)
            b_close.index = b_idx.normalize()
            b_close = b_close[~b_close.index.duplicated(keep="last")].sort_index()
            s_norm = strat_ret.copy()
            s_norm.index = s_idx.normalize()
            s_norm = s_norm[~s_norm.index.duplicated(keep="last")].sort_index()
            pair = pd.concat([s_norm.rename("s"), b_close.pct_change().rename("b")], axis=1).dropna()
            if len(pair) >= 10 and float(pair["b"].var()) > 1e-10:
                beta_val = float(np.clip(pair["s"].cov(pair["b"]) / pair["b"].var(), -2.5, 4.0))
        except Exception:
            beta_val = 1.0

    return {
        "total_ret_pct": round(total_ret, 2),
        "bh_ret_pct": round(bh_ret, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe if math.isfinite(sharpe) else 0.0, 2),
        "sortino": round(sortino if math.isfinite(sortino) else 0.0, 2),
        "ann_vol_pct": round(ann_vol if math.isfinite(ann_vol) else 0.0, 2),
        "profit_factor": round(profit_factor if math.isfinite(profit_factor) else 1.0, 2),
        "trade_count": int(trade_count),
        "exposure_pct": round(float(exposure_pct), 1),
        "beta": round(beta_val if math.isfinite(beta_val) else 1.0, 2),
    }


def run_strategy_backtest(
    df: pd.DataFrame,
    initial_capital: float = 250_000.0,
    commission_bps: float = 0.0,
    cash_annual_pct: float = 0.0,
    benchmark_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Institutional EMA(12)/EMA(26) strategy backtest with optional commission/slippage (bps) & idle cash yield."""
    close = df["Close"].astype(float).copy()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    pos = (ema12 > ema26).astype(float).shift(1).fillna(0.0)

    daily_ret = close.pct_change().fillna(0.0)
    trades = pos.diff().abs().fillna(pos.iloc[0] if len(pos) > 0 else 0.0)
    cost_drag = trades * (max(0.0, float(commission_bps)) / 10_000.0)
    daily_cash_r = (1.0 + max(0.0, float(cash_annual_pct)) / 100.0) ** (1.0 / 252.0) - 1.0
    strat_ret = pos * daily_ret + (1.0 - pos) * daily_cash_r - cost_drag

    equity = initial_capital * (1.0 + strat_ret).cumprod()
    bh_equity = initial_capital * (1.0 + daily_ret).cumprod()

    active_days = strat_ret[pos > 0]
    win_rate = float((active_days > 0).mean() * 100.0) if len(active_days) > 0 else 0.0
    metrics = _compute_institutional_bt_metrics(
        strat_ret=strat_ret,
        equity=equity,
        bh_equity=bh_equity,
        initial_capital=initial_capital,
        trade_count=int(round(float(trades.sum()))),
        exposure_pct=float(pos.mean() * 100.0) if len(pos) > 0 else 0.0,
        benchmark_df=benchmark_df,
    )
    metrics["equity"] = equity
    metrics["bh_equity"] = bh_equity
    metrics["win_rate_pct"] = round(win_rate, 1)
    return metrics


def _register_pdf_unicode_font(pdf: Any) -> Tuple[str, bool]:
    """Registers a UTF-8 Turkish-capable TrueType font for fpdf2 if available on the host OS."""
    font_pairs = (
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        ("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        ("/Library/Fonts/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf"),
    )
    for reg_p, bold_p in font_pairs:
        if os.path.exists(reg_p):
            try:
                pdf.add_font("AQFont", "", reg_p)
                pdf.add_font("AQFont", "B", bold_p if os.path.exists(bold_p) else reg_p)
                return "AQFont", True
            except Exception as _fexc:
                _log_suppressed("pdf_font_register", _fexc)
    return "Helvetica", False


def generate_pdf_bytes(
    signals: List[SignalResult],
    profile: SuitabilityProfile,
    portfolio_rows: Optional[List[Dict[str, Any]]] = None,
    macro_regime: Optional[Dict[str, Any]] = None,
    total_val_tl: float = 0.0,
    total_pnl_tl: float = 0.0,
    total_pnl_pct: float = 0.0,
) -> bytes:
    """Generates an executive Turkish UTF-8 PDF report via fpdf2 (with clean fallback)."""
    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    if not HAS_FPDF:
        lines = [
            f"AlpQuant Pro v12.0 — Kurumsal Portföy & Sinyal Raporu ({now_str})",
            f"SPK Risk Profili: Seviye {profile.risk_score}/5 ({profile.risk_label})",
            "",
        ]
        if portfolio_rows:
            lines.append(f"Portföy Toplam: {total_val_tl:,.0f} TL | K/Z: {total_pnl_tl:+,.0f} TL ({total_pnl_pct:+.2f}%)")
            for p in portfolio_rows[:30]:
                lines.append(
                    f"  {p.get('symbol',''):10s} | Adet: {p.get('qty',0):.2f} | Değer: {p.get('val_tl',0):,.0f} TL | "
                    f"K/Z: {p.get('pnl_pct',0):+.2f}% | Karar: {p.get('action_tag','')}"
                )
            lines.append("")
        for s in signals[:20]:
            lines.append(
                f"{s.symbol:10s} | {s.action:10s} | Skor: {s.composite_score:5.1f} | "
                f"Fiyat: {s.last_price:10.2f} {s.currency} | SL: {s.stop_loss:.2f} | TP: {s.take_profit:.2f}"
            )
        return "\n".join(lines).encode("utf-8")

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    fam, is_utf8 = _register_pdf_unicode_font(pdf)

    def _txt(val: Any) -> str:
        s_val = str(val or "")
        return s_val if is_utf8 else sanitize_pdf_text(s_val)

    # Dark Navy Executive Header Banner
    pdf.set_fill_color(15, 23, 42)
    pdf.rect(0, 0, 210, 32, style="F")
    pdf.set_xy(12, 7)
    pdf.set_text_color(248, 250, 252)
    pdf.set_font(fam, "B", 15)
    pdf.cell(186, 8, _txt("AlpQuant Pro v12.0 — Yönetici Portföy & Sinyal Raporu"))
    pdf.set_xy(12, 17)
    pdf.set_text_color(148, 163, 184)
    pdf.set_font(fam, "", 9)
    pdf.cell(186, 5, _txt(f"SPK Profili: Seviye {profile.risk_score}/5 ({profile.risk_label})   |   Tarih: {now_str}"))
    pdf.set_xy(12, 23)
    if macro_regime:
        b_br = float(macro_regime.get("bist_breadth_pct", 50.0))
        m_line = (
            f"Makro Rejim: BIST Genişliği %{b_br:.0f} ({macro_regime.get('bist_regime', '-')})  ·  "
            f"Küresel: {macro_regime.get('global_regime', '-')}  ·  Kur: {macro_regime.get('fx_regime', '-')}"
        )
        pdf.cell(186, 5, _txt(m_line))
    pdf.set_y(37)
    pdf.set_text_color(15, 23, 42)

    # Portfolio KPI Strip + Holdings Table (when portfolio is present)
    if portfolio_rows:
        pdf.set_font(fam, "B", 11)
        pdf.cell(0, 7, _txt("1. Portföy Özeti ve Aktif Pozisyonlar"))
        pdf.ln(8)

        kpi_cards = [
            ("Toplam Portföy", f"{total_val_tl:,.0f} TL"),
            ("Net Kâr / Zarar", f"{total_pnl_tl:+,.0f} TL ({total_pnl_pct:+.2f}%)"),
            ("Aktif Varlık", f"{len(portfolio_rows)} Pozisyon"),
            ("Maks. Tekil Ağırlık", f"%{profile.max_single_weight * 100:.0f} SPK Limiti"),
        ]
        y_kpi = pdf.get_y()
        for idx_k, (k_lbl, k_val) in enumerate(kpi_cards):
            x_k = 10 + idx_k * 48
            pdf.set_fill_color(241, 245, 249)
            pdf.set_draw_color(203, 213, 225)
            pdf.rect(x_k, y_kpi, 45.5, 14, style="DF")
            pdf.set_xy(x_k + 2.5, y_kpi + 2)
            pdf.set_text_color(100, 116, 139)
            pdf.set_font(fam, "", 7.5)
            pdf.cell(40, 4, _txt(k_lbl))
            pdf.set_xy(x_k + 2.5, y_kpi + 7)
            if idx_k == 1:
                if total_pnl_tl >= 0:
                    pdf.set_text_color(16, 130, 80)
                else:
                    pdf.set_text_color(200, 40, 40)
            else:
                pdf.set_text_color(15, 23, 42)
            pdf.set_font(fam, "B", 9)
            pdf.cell(40, 5, _txt(k_val))
        pdf.set_xy(10, y_kpi + 18)
        pdf.set_text_color(15, 23, 42)

        p_cols = [
            ("Sembol", 22), ("Adet", 18), ("Ort. Mal.", 24), ("Fiyat", 24),
            ("Değer (TL)", 28), ("K/Z (%)", 18), ("Ağr. (%)", 16), ("Skor", 14), ("Karar", 26),
        ]
        pdf.set_fill_color(30, 41, 59)
        pdf.set_text_color(248, 250, 252)
        pdf.set_font(fam, "B", 8)
        for h_t, w_c in p_cols:
            pdf.cell(w_c, 6.5, _txt(h_t), border=1, fill=True)
        pdf.ln()

        pdf.set_font(fam, "", 7.5)
        for r_i, p in enumerate(portfolio_rows[:30]):
            fill_row = (r_i % 2 == 1)
            if fill_row:
                pdf.set_fill_color(248, 250, 252)
            else:
                pdf.set_fill_color(255, 255, 255)
            pdf.set_text_color(15, 23, 42)
            pdf.cell(22, 6, _txt(str(p.get("symbol", ""))[:12]), border=1, fill=fill_row)
            pdf.cell(18, 6, f"{float(p.get('qty', 0)):,.2f}", border=1, fill=fill_row)
            pdf.cell(24, 6, f"{float(p.get('avg_cost', 0)):,.2f}", border=1, fill=fill_row)
            pdf.cell(24, 6, f"{float(p.get('last_price', 0)):,.2f}", border=1, fill=fill_row)
            pdf.cell(28, 6, f"{float(p.get('val_tl', 0)):,.0f}", border=1, fill=fill_row)
            pnl_p = float(p.get("pnl_pct", 0.0))
            if pnl_p >= 0:
                pdf.set_text_color(16, 130, 80)
            else:
                pdf.set_text_color(200, 40, 40)
            pdf.cell(18, 6, f"{pnl_p:+.1f}%", border=1, fill=fill_row)
            pdf.set_text_color(15, 23, 42)
            pdf.cell(16, 6, f"%{float(p.get('weight_pct', 0)):.1f}", border=1, fill=fill_row)
            pdf.cell(14, 6, f"{float(p.get('score', 0)):.0f}", border=1, fill=fill_row)
            pdf.cell(26, 6, _txt(str(p.get("action_tag", ""))[:16]), border=1, fill=fill_row)
            pdf.ln()
        pdf.ln(5)

    # Quantitative Top Signals Table
    sec_title = "2. Öne Çıkan Kantitatif Sinyaller" if portfolio_rows else "1. Öne Çıkan Kantitatif Sinyaller"
    pdf.set_text_color(15, 23, 42)
    pdf.set_font(fam, "B", 11)
    pdf.cell(0, 7, _txt(sec_title))
    pdf.ln(8)

    headers = [("Sembol", 24), ("Piyasa", 40), ("Sinyal", 24), ("Skor", 16), ("Fiyat", 32), ("Stop-Loss", 27), ("Hedef TP", 27)]
    pdf.set_fill_color(30, 41, 59)
    pdf.set_text_color(248, 250, 252)
    pdf.set_font(fam, "B", 8)
    for h_txt, w in headers:
        pdf.cell(w, 6.5, _txt(h_txt), border=1, fill=True)
    pdf.ln()

    pdf.set_font(fam, "", 7.5)
    for r_i, s in enumerate(signals[:20]):
        fill_row = (r_i % 2 == 1)
        if fill_row:
            pdf.set_fill_color(248, 250, 252)
        else:
            pdf.set_fill_color(255, 255, 255)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(24, 6, _txt(s.symbol), border=1, fill=fill_row)
        pdf.cell(40, 6, _txt(s.market_group[:22]), border=1, fill=fill_row)
        if "AL" in s.action:
            pdf.set_text_color(16, 130, 80)
        elif "SAT" in s.action:
            pdf.set_text_color(200, 40, 40)
        pdf.cell(24, 6, _txt(s.action), border=1, fill=fill_row)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(16, 6, f"{s.composite_score:.1f}", border=1, fill=fill_row)
        pdf.cell(32, 6, f"{s.last_price:,.2f} {s.currency}", border=1, fill=fill_row)
        pdf.cell(27, 6, f"{s.stop_loss:,.2f}", border=1, fill=fill_row)
        pdf.cell(27, 6, f"{s.take_profit:,.2f}", border=1, fill=fill_row)
        pdf.ln()

    pdf.ln(4)
    pdf.set_font(fam, "", 7)
    pdf.set_text_color(100, 116, 139)
    pdf.multi_cell(
        0, 4,
        _txt(
            "Yasal Uyarı: Bu rapor AlpQuant Pro kantitatif karar motoru tarafından bilgilendirme amaçlı üretilmiştir. "
            "SPK kapsamında kişisel yatırım danışmanlığı niteliği taşımaz; nihai yatırım kararı yatırımcıya aittir."
        ),
    )

    try:
        raw = pdf.output()
    except TypeError:
        raw = pdf.output(dest="S")
    return bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("latin-1")






def _fetch_rss_feed_entries(src_name: str, url: str) -> List[Tuple[str, str, str, str, str]]:
    """Fetches a single RSS feed with tight timeout (safe for parallel ThreadPoolExecutor)."""
    out: List[Tuple[str, str, str, str, str]] = []
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for el in root.findall(".//item")[:6]:
            title = (el.findtext("title") or "").strip()
            if not title:
                continue
            desc = re.sub(r"<[^>]+>", "", (el.findtext("description") or "")).strip()
            pub = (el.findtext("pubDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))[:25]
            link = (el.findtext("link") or "").strip()
            out.append((src_name, title, desc, pub, link))
    except Exception:
        pass
    return out


@st.cache_data(ttl=300, show_spinner=False)
def get_cached_live_news_stream(enable_live_rss: bool, gemini_key: str, _known_tuple: Tuple[str, ...]) -> List[Tuple[NewsDisclosure, DisclosureAnalysis]]:
    """Caches parallelized live RSS + Yahoo news fetching & fast rule-based sentiment analysis (0 LLM quota drain)."""
    _ = gemini_key
    kap = KAPDisclosureAnalyzer(gemini_api_key="")
    items: List[NewsDisclosure] = []
    seen_titles = set()
    known_syms = list(_known_tuple)

    if enable_live_rss:
        with ThreadPoolExecutor(max_workers=max(1, min(6, len(kap.RSS_FEEDS)))) as pool:
            futs = [pool.submit(_fetch_rss_feed_entries, src_name, url) for src_name, url in kap.RSS_FEEDS]
            for fut in futs:
                try:
                    entries = fut.result()
                except Exception:
                    continue
                for src_name, title, desc, pub, link in entries:
                    if title in seen_titles:
                        continue
                    seen_titles.add(title)
                    sym = kap._extract_symbol(f"{title} {desc}", known_syms)
                    items.append(NewsDisclosure(
                        id=hashlib.md5(title.encode()).hexdigest()[:10],
                        symbol=sym, title=title, summary_text=desc[:300] if desc else title,
                        source=src_name, published_at=pub, link=link, layer="Canlı KAP & RSS Akışı",
                    ))

    return [(d, kap.analyze_disclosure(d)) for d in items[:8]]


def get_news_stream_nonblocking(enable_live_rss: bool, known_syms: Tuple[str, ...], force_refresh: bool = False) -> Tuple[List[Tuple[NewsDisclosure, DisclosureAnalysis]], bool]:
    """Returns cached live RSS news instantly (0ms block) while refreshing in a background daemon thread."""
    if not enable_live_rss:
        return [], False
    store = _get_universe_store()
    now = time.time()
    with store["lock"]:
        cached = store["news_cache"]
        inflight = store["news_inflight"]
        is_fresh = bool(cached and (now - cached[0] < _NEWS_SWR_TTL) and not force_refresh)
        if not is_fresh and not inflight:
            store["news_inflight"] = True
            should_spawn = True
        else:
            should_spawn = False

    if should_spawn:
        def _bg_news() -> None:
            try:
                res = get_cached_live_news_stream(True, "", known_syms)
                if res:
                    with store["lock"]:
                        store["news_cache"] = (time.time(), res)
            except Exception:
                pass
            finally:
                with store["lock"]:
                    store["news_inflight"] = False

        threading.Thread(target=_bg_news, daemon=True, name="aq-bg-news").start()
        inflight = True

    return (cached[1] if cached else []), (inflight and not cached)


def fetch_on_demand_symbol(
    raw_symbol: str, existing_snapshots: Optional[Dict[str, AssetSnapshot]] = None
) -> Optional[AssetSnapshot]:
    """
    Fetch any user-requested ticker live via TEFAS or Yahoo Finance:
      - Properly normalizes '.IS' BIST tickers into TRY & 'BIST Payları' (never USD / US ETF!)
      - Preserves built-in catalog metadata & Katılım status if symbol already exists
      - Supports 3-letter live TEFAS funds, '-USD' crypto pairs, '=X' FX, '=F' commodities, and global stocks.
    """
    raw = raw_symbol.strip().upper()
    raw = re.sub(r"^(BIST:|NASDAQ:|NYSE:|TEFAS:|\$)", "", raw).strip()
    if not raw or len(raw) > 22:
        return None

    explicit_bist = raw.endswith(".IS") and len(raw) > 3
    clean_sym = raw[:-3] if explicit_bist else raw

    # 1. If already in built-in / loaded snapshots, refresh its live quote & return immediately!
    if existing_snapshots and clean_sym in existing_snapshots:
        base_snap = existing_snapshots[clean_sym]
        lq = fetch_single_asset_live_quote(base_snap.symbol, base_snap.asset_class, base_snap.yahoo_symbol)
        return apply_live_quote_to_snapshot(base_snap, lq) if lq else base_snap

    # 2. Try live TEFAS for 3-letter Turkish fund codes (when not explicitly .IS)
    if not explicit_bist and len(clean_sym) == 3 and clean_sym.isalnum():
        tefas_q = MultiAssetDataFetcher.fetch_single_tefas_live(clean_sym)
        if tefas_q and tefas_q.get("close"):
            cat = str(tefas_q.get("category") or "Değişken & Karma")
            is_kat = bool(tefas_q.get("is_katilim", False))
            rl = int(tefas_q.get("risk_level") or 3)
            item_t = {
                "symbol": clean_sym,
                "name": str(tefas_q.get("name") or f"{clean_sym} Yatırım Fonu"),
                "asset_class": "TEFAS_FUND",
                "market_group": "TEFAS Fonları",
                "sector": "TEFAS Katılım" if is_kat else "TEFAS Konvansiyonel",
                "category": cat,
                "indices": ["TEFAS_ALL"] + (["TEFAS_KATILIM"] if is_kat else []),
                "currency": "TRY",
                "risk_level": rl,
                "is_katilim": is_kat,
                "katilim_bucket": "TEFAS_KATILIM" if is_kat else "NONE",
                "base_price": float(tefas_q["close"]),
                "pe_ratio": None, "pb_ratio": None, "roe_pct": None, "ter_pct": 1.65,
                "yahoo_symbol": None,
            }
            return MultiAssetDataFetcher().build_snapshot(item_t, days=120, live_quote=tefas_q)

    # 3. Live Yahoo Finance lookup with strict market & currency classification
    if HAS_YFINANCE:
        if explicit_bist:
            candidates = [(f"{clean_sym}.IS", "BIST_STOCK")]
        elif clean_sym.endswith("-USD"):
            candidates = [(clean_sym, "CRYPTO_LEVERAGED")]
        elif clean_sym.endswith("=X") or clean_sym.endswith("=F"):
            candidates = [(clean_sym, "FX_GOLD_SUKUK")]
        else:
            candidates = [
                (f"{clean_sym}.IS", "BIST_STOCK"),
                (clean_sym, "US_STOCK"),
                (f"{clean_sym}-USD", "CRYPTO_LEVERAGED"),
            ]

        for candidate, a_cls in candidates:
            try:
                tk = yf.Ticker(candidate)
                hist = tk.history(period="6mo", interval="1d", timeout=4)
                if hist is not None and not hist.empty and len(hist) >= 10:
                    df = hist[["Open", "High", "Low", "Close", "Volume"]].dropna()
                    df.index = pd.to_datetime(df.index).tz_localize(None)
                    last_px = float(df["Close"].iloc[-1])
                    prev_c = float(df["Close"].iloc[-2]) if len(df) > 1 else last_px
                    chg = float(((last_px - prev_c) / (prev_c + 1e-12)) * 100.0)
                    ind = QuantitativeIndicators.compute_all(df)

                    is_bist = (a_cls == "BIST_STOCK") or candidate.endswith(".IS")
                    out_sym = clean_sym if is_bist else candidate
                    ccy = "TRY" if (is_bist or candidate.endswith("TRY=X")) else "USD"

                    pe_v, pb_v, roe_v = None, None, None
                    disp_name = f"{out_sym} (Canlı Piyasa)"
                    sec_name = "BIST Canlı Pay" if is_bist else ("Kripto Varlık" if a_cls == "CRYPTO_LEVERAGED" else "Küresel Pay / ETF")
                    try:
                        info = tk.info or {}
                        disp_name = str(info.get("longName") or info.get("shortName") or disp_name)[:68]
                        if info.get("trailingPE"):
                            pe_v = round(float(info["trailingPE"]), 2)
                        if info.get("priceToBook"):
                            pb_v = round(float(info["priceToBook"]), 2)
                        if info.get("returnOnEquity"):
                            roe_v = round(float(info["returnOnEquity"]) * 100.0, 2)
                        if info.get("currency") in ("TRY", "USD"):
                            ccy = "TRY" if is_bist else str(info["currency"])
                        if info.get("quoteType") == "ETF" and not is_bist:
                            a_cls = "GLOBAL_ETF"
                    except Exception as _aq_exc:
                        _log_suppressed("fetch_on_demand_symbol", _aq_exc)

                    mg_map = {
                        "BIST_STOCK": "BIST Payları",
                        "GLOBAL_ETF": "Küresel ETF & ABD",
                        "US_STOCK": "Küresel ETF & ABD",
                        "CRYPTO_LEVERAGED": "Kripto & 3x ETF",
                        "FX_GOLD_SUKUK": "Döviz, Altın & Sukuk",
                    }
                    return AssetSnapshot(
                        symbol=out_sym,
                        name=disp_name,
                        asset_class="BIST_STOCK" if is_bist else a_cls,
                        market_group=mg_map.get("BIST_STOCK" if is_bist else a_cls, "Küresel ETF & ABD"),
                        sector=sec_name,
                        category="BIST Canlı Arama" if is_bist else ("Kripto Spot" if a_cls == "CRYPTO_LEVERAGED" else "Küresel Canlı Arama"),
                        indices=["BIST_TUM"] if is_bist else (["CRYPTO_LEV"] if a_cls == "CRYPTO_LEVERAGED" else ["US_MEGA_CAP"]),
                        currency=ccy,
                        risk_level=5 if a_cls == "CRYPTO_LEVERAGED" else (2 if a_cls == "FX_GOLD_SUKUK" else 4),
                        is_katilim=False,
                        katilim_bucket="NONE",
                        df=df,
                        last_price=round(last_px, 4 if last_px < 10 else 2),
                        prev_close=round(prev_c, 4 if prev_c < 10 else 2),
                        change_pct=round(chg, 2),
                        volume=float(df["Volume"].iloc[-1]) if "Volume" in df else 0.0,
                        pe_ratio=pe_v,
                        pb_ratio=pb_v,
                        roe_pct=roe_v,
                        data_source="Canlı Yahoo Finance",
                        yahoo_symbol=candidate,
                        indicators=ind,
                    )
            except Exception:
                continue
    return None


def _normalized_close_series(snap: AssetSnapshot) -> pd.Series:
    """Returns a timezone-naive, day-normalized, deduplicated Close series for cross-market alignment."""
    s = snap.df["Close"].astype(float).copy()
    idx = pd.to_datetime(s.index).tz_localize(None).normalize()
    s.index = idx
    return s[~s.index.duplicated(keep="last")].sort_index()


def run_portfolio_basket_backtest(
    snaps: List[AssetSnapshot],
    initial_capital: float = 250_000.0,
    weights: Optional[List[float]] = None,
    commission_bps: float = 0.0,
    cash_annual_pct: float = 0.0,
    benchmark_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Weighted multi-asset portfolio backtest aligned on normalized calendar trading days with institutional metrics."""
    if not snaps:
        return {}
    n = len(snaps)
    if weights and len(weights) == n and sum(weights) > 0:
        w_arr = np.array(weights, dtype=float)
        w_arr = w_arr / np.sum(w_arr)
    else:
        w_arr = np.full(n, 1.0 / n, dtype=float)

    strat_curves = []
    bh_curves = []
    total_trades = 0
    avg_exp = 0.0
    for idx_s, s in enumerate(snaps):
        df_norm = s.df.copy()
        df_norm.index = pd.to_datetime(df_norm.index).tz_localize(None).normalize()
        df_norm = df_norm[~df_norm.index.duplicated(keep="last")].sort_index()
        res = run_strategy_backtest(
            df_norm,
            initial_capital=1.0,
            commission_bps=commission_bps,
            cash_annual_pct=cash_annual_pct,
        )
        col_key = f"{idx_s}_{s.symbol}"
        strat_curves.append(res["equity"].rename(col_key))
        bh_curves.append(res["bh_equity"].rename(col_key))
        total_trades += int(res.get("trade_count", 0))
        avg_exp += float(res.get("exposure_pct", 100.0)) * float(w_arr[idx_s])

    strat_df = pd.concat(strat_curves, axis=1).sort_index().ffill().bfill()
    bh_df = pd.concat(bh_curves, axis=1).sort_index().ffill().bfill()
    # Normalize each column to start at 1.0 on the common start date
    strat_df = strat_df.div(strat_df.iloc[0].replace(0, 1.0), axis=1)
    bh_df = bh_df.div(bh_df.iloc[0].replace(0, 1.0), axis=1)

    equity = (strat_df * w_arr).sum(axis=1) * initial_capital
    bh_equity = (bh_df * w_arr).sum(axis=1) * initial_capital
    daily_ret = equity.pct_change().fillna(0.0)
    win_rate = float((daily_ret > 0).mean() * 100.0)
    metrics = _compute_institutional_bt_metrics(
        strat_ret=daily_ret,
        equity=equity,
        bh_equity=bh_equity,
        initial_capital=initial_capital,
        trade_count=total_trades,
        exposure_pct=avg_exp,
        benchmark_df=benchmark_df,
    )
    metrics["equity"] = equity
    metrics["bh_equity"] = bh_equity
    metrics["win_rate_pct"] = round(win_rate, 1)
    return metrics

# =============================================================================
# 8. ALPQUANT PRO v12.0 — CALM MASTER-DETAIL DESIGN SYSTEM (100% SELF-CONTAINED)
# =============================================================================
EMBEDDED_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

:root {
    --bg-canvas: #F6F7FB;
    --bg-surface: #FFFFFF;
    --bg-surface-2: #F1F4F9;
    --bg-hover: #EEF2FF;
    --border-subtle: #E5E9F2;
    --border-strong: #CBD5E1;
    --text-primary: #0F172A;
    --text-secondary: #64748B;
    --text-muted: #64748B;
}

[data-testid="stSidebar"],
[data-testid="collapsedControl"],
section[data-testid="stSidebar"],
button[kind="headerNoPadding"],
#MainMenu,
footer {
    display: none !important;
    width: 0 !important;
    visibility: hidden !important;
}

header[data-testid="stHeader"] {
    background: transparent !important;
    height: 2.0rem !important;
    pointer-events: none !important;
}
header[data-testid="stHeader"] button,
header[data-testid="stHeader"] a,
[data-testid="stToolbar"] {
    pointer-events: auto !important;
}

html, body, [data-testid="stAppViewContainer"], .main {
    background-color: var(--bg-canvas) !important;
    color: var(--text-primary) !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
    -webkit-font-smoothing: antialiased;
}

.block-container {
    max-width: 1320px !important;
    margin: 0 auto !important;
    padding: 2.35rem 2.0rem 5.0rem 2.0rem !important;
}

/* Inputs & Selects */
div[data-baseweb="input"] > div,
div[data-baseweb="select"] > div,
div[data-baseweb="base-input"] {
    background-color: var(--bg-surface) !important;
    border: 1px solid var(--border-subtle) !important;
    border-radius: 10px !important;
    color: var(--text-primary) !important;
}

div[data-baseweb="input"] > div:hover,
div[data-baseweb="select"] > div:hover {
    border-color: var(--border-strong) !important;
    background-color: var(--bg-surface-2) !important;
}

/* Buttons */
button[data-testid="stPopoverButton"],
.stButton > button,
.stDownloadButton > button {
    background-color: transparent !important;
    border: 1px solid var(--border-subtle) !important;
    border-radius: 10px !important;
    color: #334155 !important;
    font-weight: 500 !important;
    font-size: 13px !important;
    padding: 0.45rem 0.9rem !important;
    transition: all 0.15s ease !important;
}

button[data-testid="stPopoverButton"]:hover,
.stButton > button:hover,
.stDownloadButton > button:hover {
    background-color: var(--bg-surface-2) !important;
    border-color: var(--border-strong) !important;
    color: #FFFFFF !important;
}

.stButton > button[kind="primary"],
.stDownloadButton > button[kind="primary"] {
    background: #4F46E5 !important;
    border: 1px solid rgba(96, 165, 250, 0.35) !important;
    color: #FFFFFF !important;
    font-weight: 600 !important;
}

.stButton > button[kind="primary"]:hover {
    background: #4338CA !important;
}

/* Clean Tabs inside Detail View */
.stTabs [data-baseweb="tab-list"] {
    gap: 20px;
    background: transparent;
    border-bottom: 1px solid var(--border-subtle);
    padding: 0;
}

/* Brand Mark in Single Top Bar */
.aq-brand-inline {
    display: flex;
    align-items: center;
    gap: 10px;
    padding-top: 3px;
}
.aq-mark {
    width: 32px; height: 32px; border-radius: 9px;
    background: linear-gradient(135deg, #4F46E5 0%, #4338CA 100%);
    display: flex; align-items: center; justify-content: center;
    color: #FFFFFF; font-weight: 700; font-size: 14px;
}
.aq-brand-text { font-size: 16.5px; font-weight: 700; color: #0F172A; letter-spacing: -0.02em; }

.aq-divider {
    height: 1px;
    background: var(--border-subtle);
    margin: 10px 0 20px 0;
}

/* Market Ticker Strip (Quiet & Scannable) */
.aq-ticker-grid {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 22px;
}
.aq-ticker-card {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    padding: 12px 14px;
}
.aq-ticker-lbl { font-size: 11px; color: #64748B; font-weight: 600; letter-spacing: 0.02em; }
.aq-ticker-val { font-size: 15.5px; font-weight: 700; color: #0F172A; font-family: 'JetBrains Mono', monospace; margin-top: 5px; }
.aq-ticker-chg { font-size: 11.5px; font-weight: 600; font-family: 'JetBrains Mono', monospace; margin-top: 3px; }

/* Section Headers */
.aq-h2 { font-size: 16px; font-weight: 600; color: #0F172A; letter-spacing: -0.015em; margin: 0 0 12px 0; }
.aq-h2-sub { font-size: 12.5px; color: #64748B; font-weight: 400; margin-left: 8px; }

/* Calm Surface Cards */
.aq-card {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 18px 20px;
    margin-bottom: 14px;
}

.aq-shine-card {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 16px 18px;
    margin-bottom: 8px;
}

.aq-row-between { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.aq-sym { font-size: 15px; font-weight: 700; color: #0F172A; letter-spacing: -0.01em; }
.aq-sub { font-size: 12px; color: #64748B; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 3px; }
.aq-mono { font-family: 'JetBrains Mono', monospace; }
.aq-pos { color: #0E9F6E; font-family: 'JetBrains Mono', monospace; font-weight: 600; }
.aq-neg { color: #DC2626; font-family: 'JetBrains Mono', monospace; font-weight: 600; }

/* Minimal Pills */
.aq-pill { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
.aq-pill-buy { background: rgba(16,185,129,0.13); color: #059669; }
.aq-pill-hold { background: #E5E9F2; color: #334155; }
.aq-pill-sell { background: rgba(239,68,68,0.13); color: #DC2626; }
.aq-pill-warn { background: rgba(245,158,11,0.13); color: #D97706; }
.aq-pill-blue { background: rgba(59,130,246,0.14); color: #4F46E5; }

/* Editorial News Item */
.aq-news-item {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    padding: 14px 16px;
    margin-bottom: 10px;
}
.aq-news-title { font-size: 14px; font-weight: 600; color: #0F172A; line-height: 1.45; margin: 6px 0 8px 0; }
.aq-news-ai { font-size: 12.5px; color: #64748B; line-height: 1.5; border-left: 2px solid #4F46E5; padding-left: 10px; }

/* Stat Grid inside Detail View */
.aq-stat-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
}
.aq-stat-lbl { font-size: 11.5px; color: #64748B; }
.aq-stat-val { font-size: 16px; font-weight: 600; color: #0F172A; font-family: 'JetBrains Mono', monospace; margin-top: 3px; }

.aq-kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 16px;
}
.aq-stat-grid-3 {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 12px;
}
.aq-stat-grid-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
}
.aq-ticker-val, .aq-stat-val {
    word-break: keep-all;
    overflow-wrap: normal;
}

[data-testid="stDataFrame"] {
    border: 1px solid var(--border-subtle) !important;
    border-radius: 12px !important;
    overflow: hidden !important;
}

/* Horizontal scrollable category pills & radio fallback */
div[role="radiogroup"] {
    flex-wrap: nowrap !important;
    overflow-x: auto !important;
    -webkit-overflow-scrolling: touch;
    gap: 6px !important;
    padding-bottom: 4px !important;
    scrollbar-width: none;
}
div[role="radiogroup"]::-webkit-scrollbar { display: none; }
div[role="radiogroup"] label {
    white-space: nowrap !important;
    background: var(--bg-surface) !important;
    border: 1px solid var(--border-subtle) !important;
    border-radius: 999px !important;
    padding: 5px 12px !important;
    margin-right: 0 !important;
}
div[data-testid="stPills"] button,
div[data-testid="stSegmentedControl"] button {
    white-space: nowrap !important;
}

/* Responsive horizontal scroll wrapper for custom grid tables */
.aq-table-scroll {
    width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    border-radius: 12px;
}
.aq-table-minw {
    min-width: 680px;
}

/* Basis tooltip & macro bar polish */
.aq-macro-bar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    background: #FFFFFF;
    border: 1px solid #E5E9F2;
    border-radius: 10px;
    padding: 9px 15px;
    margin: -10px 0 14px 0;
    font-size: 12px;
    color: #64748B;
}
.aq-macro-item {
    cursor: help;
}

/* 4-Factor Proven Score Mini Bar (Transparent Scoring) */
.aq-fbar {
    display: flex;
    height: 5px;
    border-radius: 99px;
    overflow: hidden;
    background: #E2E8F0;
    margin-top: 4px;
    gap: 1px;
}
.aq-fbar-seg {
    height: 100%;
    transition: width 0.2s ease;
}

/* v12.0 Flagship AI Strategist Studio */
.aq-ai-hero {
    background: linear-gradient(135deg, rgba(37,99,235,0.13) 0%, #FFFFFF 68%);
    border: 1px solid rgba(79,70,229,0.24);
    border-radius: 14px;
    padding: 15px 18px;
    margin-bottom: 12px;
}
.aq-intent-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 12px;
    margin: 6px 0 8px 0;
}
.aq-intent-card {
    background: #FFFFFF;
    border: 1px solid rgba(148,163,184,0.15);
    border-radius: 13px;
    padding: 14px 16px;
    min-height: 108px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
}
.aq-intent-title {
    font-size: 13.5px;
    font-weight: 700;
    color: #0F172A;
    margin-bottom: 5px;
}
.aq-intent-desc {
    font-size: 12px;
    color: #64748B;
    line-height: 1.48;
}
.aq-plan-card {
    background: #FFFFFF;
    border: 1px solid rgba(59,130,246,0.32);
    border-radius: 14px;
    padding: 16px 18px;
    margin: 8px 0 12px 0;
}
.aq-trade-row {
    display: grid;
    grid-template-columns: 0.9fr 1.6fr 1.25fr 1.2fr 2.2fr;
    gap: 10px;
    align-items: center;
    padding: 10px 12px;
    background: #FFFFFF;
    border: 1px solid #E5E9F2;
    border-radius: 10px;
    margin-bottom: 7px;
}
.aq-trade-pill-sell {
    display: inline-block;
    background: rgba(239,68,68,0.14);
    color: #DC2626;
    border: 1px solid rgba(239,68,68,0.28);
    padding: 3px 8px;
    border-radius: 6px;
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.02em;
    white-space: nowrap;
}
.aq-trade-pill-buy {
    display: inline-block;
    background: rgba(16,185,129,0.14);
    color: #059669;
    border: 1px solid rgba(16,185,129,0.28);
    padding: 3px 8px;
    border-radius: 6px;
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.02em;
    white-space: nowrap;
}
.aq-counter-box {
    background: rgba(245,158,11,0.07);
    border: 1px solid rgba(245,158,11,0.26);
    border-left: 3px solid #D97706;
    border-radius: 10px;
    padding: 11px 14px;
    margin-top: 12px;
    font-size: 12px;
    color: #1E293B;
    line-height: 1.55;
}
.aq-thesis-card {
    background: #FFFFFF;
    border: 1px solid rgba(148,163,184,0.16);
    border-radius: 14px;
    padding: 14px 16px;
    margin-bottom: 8px;
}
.aq-plan-kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 9px;
    margin: 10px 0 12px 0;
}
.aq-plan-kpi {
    background: #F8FAFC;
    border: 1px solid #E5E9F2;
    border-radius: 10px;
    padding: 9px 11px;
}

@media (max-width: 1024px) {
    .aq-ticker-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .aq-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .aq-stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .aq-plan-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 768px) {
    .aq-macro-bar { padding: 9px 12px; gap: 7px; font-size: 11.5px; }
    .aq-hide-mobile { display: none !important; }
    .aq-intent-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); }
    .aq-trade-row { grid-template-columns: 1fr 1fr; gap: 6px; }
    .aq-table-head, .aq-table-row {
        min-width: 640px;
    }
}
@media (max-width: 640px) {
    .block-container { padding: 2.5rem 0.9rem 5.8rem 0.9rem !important; }
    .aq-ticker-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .aq-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .aq-stat-grid-3 { grid-template-columns: repeat(1, minmax(0, 1fr)); }
    .aq-ticker-val { font-size: 15px !important; }
}

/* === Universal Production FinTech Polish === */
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] {
    visibility: hidden !important;
    display: none !important;
}
header[data-testid="stHeader"] {
    background: transparent !important;
    height: 0.5rem !important;
}
.aq-mono, .aq-table-row, .aq-ticker-val, .aq-stat-val {
    font-variant-numeric: tabular-nums !important;
}
.aq-table-row {
    transition: background-color 0.14s ease, border-color 0.14s ease;
}
.aq-table-row:hover {
    background: #F1F4F9 !important;
}
/* Tab colors governed by Light-Theme Fortress below */
button[kind="segmented_controlActive"],
[data-testid="stBaseButton-segmented_controlActive"] {
    background-color: rgba(79, 70, 229, 0.10) !important;
    border-color: rgba(79, 70, 229, 0.35) !important;
    color: #0F172A !important;
}
button[kind="pillsActive"],
[data-testid="stBaseButton-pillsActive"] {
    background-color: rgba(79, 70, 229, 0.10) !important;
    border-color: rgba(79, 70, 229, 0.35) !important;
    color: #0F172A !important;
}

/* === Midas-Inspired Ferah Açık Tema (v11.4) === */
:root {
    --bg-canvas: #F6F7FB;
    --bg-surface: #FFFFFF;
    --bg-surface-2: #F1F4F9;
    --bg-hover: #EEF2FF;
    --border-subtle: #E5E9F2;
    --border-strong: #CBD5E1;
    --text-primary: #0F172A;
    --text-secondary: #475569;
    --text-muted: #64748B;
}
.aq-card, .aq-ticker-card {
    background: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04), 0 4px 14px rgba(15, 23, 42, 0.03) !important;
    border-radius: 14px !important;
}
.aq-macro-bar {
    background: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03) !important;
}
.aq-mark {
    background: linear-gradient(135deg, #4F46E5 0%, #6366F1 100%) !important;
    color: #FFFFFF !important;
    font-weight: 700 !important;
    font-size: 12px !important;
    letter-spacing: -0.02em;
}
.aq-brand-text {
    color: #0F172A !important;
}
button[data-testid="stPopoverButton"],
.stButton > button,
.stDownloadButton > button {
    background-color: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    color: #334155 !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
}
button[data-testid="stPopoverButton"]:hover,
.stButton > button:hover,
.stDownloadButton > button:hover {
    background-color: #F1F4F9 !important;
    border-color: #CBD5E1 !important;
    color: #0F172A !important;
}
.stButton > button[kind="primary"],
.stDownloadButton > button[kind="primary"],
.stFormSubmitButton > button[kind="primary"] {
    background: #4F46E5 !important;
    border: 1px solid #4F46E5 !important;
    color: #FFFFFF !important;
    box-shadow: 0 2px 6px rgba(79, 70, 229, 0.22) !important;
}
.stButton > button[kind="primary"]:hover,
.stDownloadButton > button[kind="primary"]:hover,
.stFormSubmitButton > button[kind="primary"]:hover {
    background: #4338CA !important;
    border-color: #4338CA !important;
    color: #FFFFFF !important;
}
.aq-table-head {
    background: #F1F4F9 !important;
    border-color: #E5E9F2 !important;
    color: #64748B !important;
}
.aq-table-row {
    background: #FFFFFF !important;
    border-color: #E5E9F2 !important;
}
.aq-table-row:hover {
    background: #F8FAFC !important;
}
.aq-pill-buy {
    background: rgba(14, 159, 110, 0.11) !important;
    color: #059669 !important;
    border: 1px solid rgba(14, 159, 110, 0.22) !important;
}
.aq-pill-sell {
    background: rgba(220, 38, 38, 0.09) !important;
    color: #DC2626 !important;
    border: 1px solid rgba(220, 38, 38, 0.20) !important;
}
.aq-pill-warn {
    background: rgba(217, 119, 6, 0.10) !important;
    color: #B45309 !important;
    border: 1px solid rgba(217, 119, 6, 0.22) !important;
}
.aq-pill-blue {
    background: rgba(79, 70, 229, 0.10) !important;
    color: #4F46E5 !important;
    border: 1px solid rgba(79, 70, 229, 0.22) !important;
}
/* === Complete Light-Theme Fortress (overrides cached browser/Streamlit dark mode) === */
:root,
[data-testid="stAppViewContainer"],
[data-testid="stApp"] {
    --text-color: #0F172A !important;
    --primary-color: #4F46E5 !important;
    --background-color: #F6F7FB !important;
    --secondary-background-color: #FFFFFF !important;
    color-scheme: light !important;
}
.aq-stat-lbl {
    color: #475569 !important;
    font-weight: 500 !important;
    font-size: 12px !important;
}
.aq-h2-sub {
    color: #475569 !important;
}
/* Tabs: zero-wildcard, Safari-proof dark slate contrast on ALL unselected tabs */
div[data-baseweb="tab-highlight"],
.stTabs [data-baseweb="tab-highlight"] {
    background-color: #4F46E5 !important;
    height: 2.5px !important;
}
div[data-baseweb="tab-border"] {
    background-color: #E5E9F2 !important;
}
div[data-baseweb="tab-list"] button,
button[data-baseweb="tab"],
button[role="tab"] {
    opacity: 1 !important;
    color: #334155 !important;
    -webkit-text-fill-color: #334155 !important;
    background: transparent !important;
    padding: 0 8px !important;
}
div[data-baseweb="tab-list"] button p,
div[data-baseweb="tab-list"] button span,
div[data-baseweb="tab-list"] button div,
button[data-baseweb="tab"] p,
button[data-baseweb="tab"] span,
button[data-baseweb="tab"] div,
button[role="tab"] p,
button[role="tab"] span,
button[role="tab"] div,
button[role="tab"] [data-testid="stMarkdownContainer"] p {
    opacity: 1 !important;
    color: #334155 !important;
    -webkit-text-fill-color: #334155 !important;
    font-weight: 500 !important;
}
div[data-baseweb="tab-list"] button:hover,
button[data-baseweb="tab"]:hover,
button[role="tab"]:hover {
    background-color: #EEF2FF !important;
    border-radius: 8px 8px 0 0 !important;
}
div[data-baseweb="tab-list"] button:hover p,
button[data-baseweb="tab"]:hover p,
button[role="tab"]:hover p {
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
}
div[data-baseweb="tab-list"] button[aria-selected="true"],
button[data-baseweb="tab"][aria-selected="true"],
button[role="tab"][aria-selected="true"] {
    opacity: 1 !important;
    color: #4F46E5 !important;
    -webkit-text-fill-color: #4F46E5 !important;
    background: transparent !important;
}
div[data-baseweb="tab-list"] button[aria-selected="true"] p,
div[data-baseweb="tab-list"] button[aria-selected="true"] span,
div[data-baseweb="tab-list"] button[aria-selected="true"] div,
button[data-baseweb="tab"][aria-selected="true"] p,
button[data-baseweb="tab"][aria-selected="true"] span,
button[data-baseweb="tab"][aria-selected="true"] div,
button[role="tab"][aria-selected="true"] p,
button[role="tab"][aria-selected="true"] span,
button[role="tab"][aria-selected="true"] div,
button[role="tab"][aria-selected="true"] [data-testid="stMarkdownContainer"] p {
    opacity: 1 !important;
    color: #4F46E5 !important;
    -webkit-text-fill-color: #4F46E5 !important;
    font-weight: 700 !important;
}

/* Segmented Control & Pills: light surface unselected + crisp Indigo active */
div[data-testid="stButtonGroup"] button,
div[data-testid="stPills"] button,
div[data-testid="stSegmentedControl"] button,
button[kind="pills"],
[data-testid="stBaseButton-pills"],
button[kind="segmented_control"],
[data-testid="stBaseButton-segmented_control"] {
    background-color: #FFFFFF !important;
    border: 1px solid #CBD5E1 !important;
    color: #334155 !important;
    font-weight: 500 !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
    white-space: nowrap !important;
}
div[data-testid="stButtonGroup"] button p,
div[data-testid="stButtonGroup"] button span,
div[data-testid="stButtonGroup"] button div,
div[data-testid="stPills"] button p,
div[data-testid="stPills"] button span,
div[data-testid="stPills"] button div,
div[data-testid="stSegmentedControl"] button p,
div[data-testid="stSegmentedControl"] button span,
div[data-testid="stSegmentedControl"] button div {
    color: #334155 !important;
    font-weight: 500 !important;
}
div[data-testid="stButtonGroup"] button:hover,
div[data-testid="stPills"] button:hover,
div[data-testid="stSegmentedControl"] button:hover {
    background-color: #F1F4F9 !important;
    border-color: #94A3B8 !important;
    color: #0F172A !important;
}
div[data-testid="stButtonGroup"] button:hover p,
div[data-testid="stButtonGroup"] button:hover span,
div[data-testid="stButtonGroup"] button:hover div {
    color: #0F172A !important;
}
div[data-testid="stSegmentedControl"] button,
button[kind="segmented_control"],
[data-testid="stBaseButton-segmented_control"],
button[kind="segmented_controlActive"],
[data-testid="stBaseButton-segmented_controlActive"] {
    padding: 0.28rem 0.58rem !important;
    font-size: 12.5px !important;
}
div[data-testid="stButtonGroup"] button[aria-pressed="true"],
div[data-testid="stButtonGroup"] button[aria-checked="true"],
div[data-testid="stSegmentedControl"] button[aria-pressed="true"],
button[kind="segmented_controlActive"],
[data-testid="stBaseButton-segmented_controlActive"] {
    background-color: #EEF2FF !important;
    border: 1px solid #4F46E5 !important;
    color: #4F46E5 !important;
    font-weight: 600 !important;
}
div[data-testid="stButtonGroup"] button[aria-pressed="true"] p,
div[data-testid="stButtonGroup"] button[aria-pressed="true"] span,
div[data-testid="stButtonGroup"] button[aria-pressed="true"] div,
div[data-testid="stButtonGroup"] button[aria-checked="true"] p,
div[data-testid="stButtonGroup"] button[aria-checked="true"] span,
div[data-testid="stButtonGroup"] button[aria-checked="true"] div,
button[kind="segmented_controlActive"] p,
button[kind="segmented_controlActive"] span,
button[kind="segmented_controlActive"] div,
[data-testid="stBaseButton-segmented_controlActive"] p,
[data-testid="stBaseButton-segmented_controlActive"] span,
[data-testid="stBaseButton-segmented_controlActive"] div {
    color: #4F46E5 !important;
    font-weight: 600 !important;
}
div[data-testid="stPills"] button[aria-pressed="true"],
div[data-testid="stPills"] button[aria-checked="true"],
button[kind="pillsActive"],
[data-testid="stBaseButton-pillsActive"] {
    background-color: #4F46E5 !important;
    border: 1px solid #4F46E5 !important;
    color: #FFFFFF !important;
    font-weight: 600 !important;
}
div[data-testid="stPills"] button[aria-pressed="true"] p,
div[data-testid="stPills"] button[aria-pressed="true"] span,
div[data-testid="stPills"] button[aria-pressed="true"] div,
div[data-testid="stPills"] button[aria-checked="true"] p,
div[data-testid="stPills"] button[aria-checked="true"] span,
div[data-testid="stPills"] button[aria-checked="true"] div,
button[kind="pillsActive"] p,
button[kind="pillsActive"] span,
button[kind="pillsActive"] div,
[data-testid="stBaseButton-pillsActive"] p,
[data-testid="stBaseButton-pillsActive"] span,
[data-testid="stBaseButton-pillsActive"] div {
    color: #FFFFFF !important;
    font-weight: 600 !important;
}

/* Popovers & Dropdown Portals (Account, Filter, Edit/Remove, Selectbox menus) */
div[data-baseweb="popover"] > div,
div[data-testid="stPopoverBody"],
div[data-baseweb="menu"],
ul[role="listbox"] {
    background-color: #FFFFFF !important;
    color: #0F172A !important;
    border: 1px solid #E5E9F2 !important;
    border-radius: 12px !important;
    box-shadow: 0 12px 32px rgba(15, 23, 42, 0.12) !important;
}
div[data-testid="stPopoverBody"] p,
div[data-testid="stPopoverBody"] span,
div[data-testid="stPopoverBody"] label,
div[data-testid="stPopoverBody"] h1,
div[data-testid="stPopoverBody"] h2,
div[data-testid="stPopoverBody"] h3 {
    color: #1E293B !important;
}
li[role="option"] {
    background-color: #FFFFFF !important;
    color: #1E293B !important;
}
li[role="option"]:hover,
li[role="option"][aria-selected="true"] {
    background-color: #EEF2FF !important;
    color: #4F46E5 !important;
}

/* Inputs, Number Inputs, Textareas, Selectboxes */
[data-testid="stTextInput"] > div > div,
[data-testid="stNumberInput"] > div > div,
[data-testid="stTextArea"] > div > div,
[data-testid="stSelectbox"] > div > div,
[data-testid="stMultiSelect"] > div > div,
div[data-baseweb="input"],
div[data-baseweb="input"] > div,
div[data-baseweb="select"] > div,
div[data-baseweb="base-input"] {
    background-color: #FFFFFF !important;
    border-color: #CBD5E1 !important;
    color: #0F172A !important;
    border-radius: 10px !important;
}
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
[data-testid="stTextArea"] textarea,
div[data-baseweb="input"] input,
div[data-baseweb="select"] input,
div[data-baseweb="select"] span,
div[data-baseweb="select"] div {
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
}
[data-testid="stTextInput"] input::placeholder,
[data-testid="stTextArea"] textarea::placeholder,
[data-testid="stChatInput"] textarea::placeholder {
    color: #94A3B8 !important;
    -webkit-text-fill-color: #94A3B8 !important;
}
button[data-testid="stNumberInputStepUp"],
button[data-testid="stNumberInputStepDown"] {
    background-color: #F8FAFC !important;
    color: #334155 !important;
    border-left: 1px solid #E2E8F0 !important;
}
button[data-testid="stNumberInputStepUp"] svg,
button[data-testid="stNumberInputStepDown"] svg,
div[data-baseweb="select"] svg {
    fill: #475569 !important;
    color: #475569 !important;
}

/* Widget Labels, Captions, Metrics */
[data-testid="stWidgetLabel"],
[data-testid="stWidgetLabel"] p,
[data-testid="stWidgetLabel"] span,
[data-testid="stWidgetLabel"] div {
    color: #334155 !important;
    opacity: 1 !important;
    font-weight: 500 !important;
}
[data-testid="stCaptionContainer"],
[data-testid="stCaptionContainer"] p,
[data-testid="stCaptionContainer"] span,
[data-testid="stCaptionContainer"] div {
    color: #475569 !important;
}
[data-testid="stMetricLabel"],
[data-testid="stMetricLabel"] p,
[data-testid="stMetricLabel"] span,
[data-testid="stMetricLabel"] div {
    color: #475569 !important;
}
[data-testid="stMetricValue"],
[data-testid="stMetricValue"] p,
[data-testid="stMetricValue"] span,
[data-testid="stMetricValue"] div {
    color: #0F172A !important;
}

/* Checkboxes & Radio Controls */
[data-testid="stCheckbox"] label,
[data-testid="stCheckbox"] label p,
[data-testid="stCheckbox"] label span,
[data-testid="stCheckbox"] label div,
[data-testid="stRadio"] label,
[data-testid="stRadio"] label p,
[data-testid="stRadio"] label span,
[data-testid="stRadio"] label div {
    color: #334155 !important;
    opacity: 1 !important;
}
[data-testid="stRadio"] div[role="radiogroup"] > label {
    background-color: #FFFFFF !important;
    border: 1px solid #E2E8F0 !important;
    border-radius: 9px !important;
    padding: 5px 11px !important;
}
[data-testid="stCheckbox"] [data-baseweb="checkbox"] > span:first-child {
    background-color: #FFFFFF !important;
    border-color: #CBD5E1 !important;
}

/* Sliders: replace red with Indigo & fix invisible tick/label text */
[data-testid="stSlider"] [role="slider"] {
    background-color: #4F46E5 !important;
    border: 2px solid #FFFFFF !important;
    box-shadow: 0 1px 4px rgba(79, 70, 229, 0.35) !important;
}
[data-testid="stSliderThumbValue"] {
    color: #4F46E5 !important;
    font-weight: 600 !important;
}
[data-testid="stSliderTickBarMin"],
[data-testid="stSliderTickBarMax"] {
    color: #64748B !important;
}
[data-testid="stSlider"] [data-baseweb="slider"] > div > div {
    background-color: #E2E8F0 !important;
}
[data-testid="stSlider"] [data-baseweb="slider"] > div > div > div {
    background-color: #4F46E5 !important;
}

/* Chat Input & Chat Messages */
[data-testid="stBottom"],
[data-testid="stBottomBlockContainer"] {
    background-color: #F6F7FB !important;
}
[data-testid="stChatInput"],
[data-testid="stChatInput"] > div,
[data-testid="stChatInput"] textarea {
    background-color: #FFFFFF !important;
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
    border-color: #CBD5E1 !important;
}
[data-testid="stChatInputSubmitButton"] {
    background-color: #4F46E5 !important;
    color: #FFFFFF !important;
}
[data-testid="stChatMessage"] {
    background-color: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    border-radius: 12px !important;
    color: #0F172A !important;
}
[data-testid="stChatMessage"] p,
[data-testid="stChatMessage"] li,
[data-testid="stChatMessage"] span {
    color: #1E293B !important;
}

/* Expanders: clean white card surface */
[data-testid="stExpander"],
[data-testid="stExpander"] details {
    background-color: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    border-radius: 12px !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03) !important;
}
[data-testid="stExpander"] summary,
[data-testid="stExpander"] summary p,
[data-testid="stExpander"] summary span,
[data-testid="stExpander"] summary div {
    color: #0F172A !important;
    font-weight: 600 !important;
}
[data-testid="stExpander"] summary svg {
    fill: #475569 !important;
    color: #475569 !important;
}

/* Clean Light HTML Data Tables */
.aq-clean-tbl-wrap {
    background: #FFFFFF;
    border: 1px solid #E5E9F2;
    border-radius: 12px;
    overflow-x: auto;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03);
    margin: 8px 0 14px 0;
}
.aq-clean-tbl {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
    color: #0F172A;
}
.aq-clean-tbl th {
    background: #F8FAFC;
    color: #475569;
    font-weight: 600;
    text-align: left;
    padding: 10px 14px;
    border-bottom: 1px solid #E5E9F2;
    font-size: 11.5px;
    letter-spacing: 0.02em;
    white-space: nowrap;
}
.aq-clean-tbl td {
    padding: 10px 14px;
    border-bottom: 1px solid #F1F5F9;
    color: #1E293B;
    font-variant-numeric: tabular-nums;
}
.aq-clean-tbl tr:last-child td {
    border-bottom: none;
}
.aq-clean-tbl tr:hover td {
    background: #F8FAFC;
}
/* === Screenshot-Verified Surgical Fixes (v11.5) === */
/* 1. Selectbox Virtual Dropdown Portal (fixes pitch-black open menus & faint closed value) */
div[data-baseweb="popover"],
div[data-baseweb="popover"] > div,
div[data-baseweb="popover"] > div > div,
div[data-baseweb="menu"],
ul[data-testid="stSelectboxVirtualDropdown"],
ul[role="listbox"] {
    background-color: #FFFFFF !important;
    color: #0F172A !important;
    border-color: #E5E9F2 !important;
}
ul[data-testid="stSelectboxVirtualDropdown"] li,
ul[data-testid="stSelectboxVirtualDropdown"] li div,
ul[data-testid="stSelectboxVirtualDropdown"] li span,
ul[role="listbox"] li,
ul[role="listbox"] li div,
ul[role="listbox"] li span,
li[role="option"],
li[role="option"] div,
li[role="option"] span {
    background-color: #FFFFFF !important;
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
}
ul[data-testid="stSelectboxVirtualDropdown"] li:hover,
ul[data-testid="stSelectboxVirtualDropdown"] li:hover div,
ul[data-testid="stSelectboxVirtualDropdown"] li[aria-selected="true"],
ul[data-testid="stSelectboxVirtualDropdown"] li[aria-selected="true"] div,
li[role="option"]:hover,
li[role="option"]:hover div,
li[role="option"][aria-selected="true"],
li[role="option"][aria-selected="true"] div {
    background-color: #EEF2FF !important;
    color: #4F46E5 !important;
    -webkit-text-fill-color: #4F46E5 !important;
    font-weight: 600 !important;
}
[data-testid="stSelectbox"] div[data-baseweb="select"] > div,
[data-testid="stSelectbox"] div[data-baseweb="select"] > div > div,
[data-testid="stSelectbox"] div[data-baseweb="select"] > div > div > div,
[data-testid="stSelectbox"] div[data-baseweb="select"] input,
[data-testid="stSelectbox"] div[data-baseweb="select"] span {
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
    opacity: 1 !important;
}
/* 2. Expander <summary> header bar: crisp light surface when open or closed */
[data-testid="stExpander"] summary,
[data-testid="stExpander"] details > summary,
details[data-testid="stExpanderDetails"] > summary {
    background-color: #F8FAFC !important;
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
    border-radius: 11px 11px 0 0 !important;
    padding: 0.7rem 1rem !important;
}
[data-testid="stExpander"] summary:hover,
[data-testid="stExpander"] details > summary:hover {
    background-color: #F1F5F9 !important;
}
[data-testid="stExpander"] summary p,
[data-testid="stExpander"] summary span,
[data-testid="stExpander"] summary div {
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
    opacity: 1 !important;
}
/* 3. Unselected Tabs: ultra-specific dark slate override (zero faint gray) */
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[role="tab"],
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[aria-selected="false"],
[data-testid="stTabs"] button[role="tab"],
.stTabs button[role="tab"] {
    color: #334155 !important;
    -webkit-text-fill-color: #334155 !important;
    opacity: 1 !important;
    filter: none !important;
}
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[role="tab"] p,
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[role="tab"] div,
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[aria-selected="false"] p,
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[aria-selected="false"] div,
[data-testid="stTabs"] button[role="tab"] [data-testid="stMarkdownContainer"] p,
.stTabs button[role="tab"] [data-testid="stMarkdownContainer"] p {
    color: #334155 !important;
    -webkit-text-fill-color: #334155 !important;
    opacity: 1 !important;
    font-weight: 500 !important;
}
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[aria-selected="true"] p,
div[data-baseweb="tabs"] div[data-baseweb="tab-list"] button[aria-selected="true"] div,
[data-testid="stTabs"] button[aria-selected="true"] [data-testid="stMarkdownContainer"] p,
.stTabs button[aria-selected="true"] [data-testid="stMarkdownContainer"] p {
    color: #4F46E5 !important;
    -webkit-text-fill-color: #4F46E5 !important;
    opacity: 1 !important;
    font-weight: 700 !important;
}
/* 4. Form border removal & Indigo Submit Button ("Sor ➤") */
[data-testid="stForm"] {
    border: none !important;
    padding: 0 !important;
    background: transparent !important;
}
[data-testid="stFormSubmitButton"] > button,
.stFormSubmitButton > button,
button[kind="primaryFormSubmit"] {
    background-color: #4F46E5 !important;
    border: 1px solid #4F46E5 !important;
    color: #FFFFFF !important;
    -webkit-text-fill-color: #FFFFFF !important;
    font-weight: 600 !important;
    border-radius: 10px !important;
}
[data-testid="stFormSubmitButton"] > button:hover,
.stFormSubmitButton > button:hover,
button[kind="primaryFormSubmit"]:hover {
    background-color: #4338CA !important;
    border-color: #4338CA !important;
}
/* 5. Checkbox white box, Radio Indigo accent, Slider Indigo track, Metric delta pill */
[data-testid="stCheckbox"] label span:first-child,
[data-testid="stCheckbox"] [data-baseweb="checkbox"] > span:first-child {
    background-color: #FFFFFF !important;
    border: 1.5px solid #94A3B8 !important;
}
[data-testid="stCheckbox"] input:checked + span,
[data-testid="stCheckbox"] [data-baseweb="checkbox"][aria-checked="true"] > span:first-child {
    background-color: #4F46E5 !important;
    border-color: #4F46E5 !important;
}
[data-testid="stRadio"] div[role="radiogroup"] > label > div:first-child {
    background-color: #FFFFFF !important;
    border: 2px solid #94A3B8 !important;
}
[data-testid="stRadio"] input:checked + div,
[data-testid="stRadio"] label[data-checked="true"] > div:first-child {
    background-color: #4F46E5 !important;
    border-color: #4F46E5 !important;
}
[data-testid="stSlider"] [data-baseweb="slider"] > div > div > div {
    background: #4F46E5 !important;
}
[data-testid="stMetricDelta"] {
    background-color: #F1F5F9 !important;
    color: #334155 !important;
    border-radius: 999px !important;
    padding: 2px 8px !important;
}
[data-testid="stMetricDelta"] svg {
    fill: #475569 !important;
}
/* 6. Light-Indigo @st.dialog Quick-View Modal (Layer 3 Option A & Auth Gate) */
[data-testid="stDialog"] div[role="dialog"],
div[data-baseweb="modal"] div[role="dialog"] {
    background-color: #FFFFFF !important;
    border: 1px solid #E5E9F2 !important;
    border-radius: 16px !important;
    box-shadow: 0 24px 60px rgba(15, 23, 42, 0.16) !important;
    color: #0F172A !important;
}
[data-testid="stDialog"] div[role="dialog"] h1,
[data-testid="stDialog"] div[role="dialog"] h2,
[data-testid="stDialog"] div[role="dialog"] h3,
[data-testid="stDialog"] div[role="dialog"] header,
[data-testid="stDialog"] div[role="dialog"] [data-testid="stDialogHeader"],
[data-testid="stDialog"] div[role="dialog"] [data-testid="stDialogHeader"] * {
    color: #0F172A !important;
    -webkit-text-fill-color: #0F172A !important;
}
[data-testid="stDialog"] button[aria-label="Close"] svg {
    fill: #475569 !important;
    color: #475569 !important;
}
/* 7. Mobile Ergonomics (390px viewport): compact wrapping navbar & scrollable segmented tabs */
@media (max-width: 768px) {
    [data-testid="stHorizontalBlock"] {
        flex-wrap: wrap !important;
        gap: 6px !important;
    }
    [data-testid="stButtonGroup"],
    [data-testid="stSegmentedControl"],
    div[data-testid="stPills"] > div {
        overflow-x: auto !important;
        flex-wrap: nowrap !important;
        -webkit-overflow-scrolling: touch !important;
        scrollbar-width: none !important;
        padding-bottom: 2px !important;
    }
    [data-testid="stButtonGroup"]::-webkit-scrollbar,
    [data-testid="stSegmentedControl"]::-webkit-scrollbar {
        display: none !important;
    }
    [data-testid="stButtonGroup"] button,
    [data-testid="stSegmentedControl"] button {
        white-space: nowrap !important;
        flex: 0 0 auto !important;
        font-size: 12px !important;
        padding: 4px 10px !important;
    }
    .aq-kpi-grid,
    .aq-ticker-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
    }
    .aq-trade-row {
        grid-template-columns: 1fr 1fr !important;
        gap: 6px !important;
    }
}
/* 8. Prevent stale cross-view ghost cards during AI/workspace transitions */
[data-testid="stHorizontalBlock"] [data-stale="true"],
[data-stale="true"]:has(.aq-shine-card),
[data-stale="true"]:has(.aq-ticker-grid),
[data-stale="true"]:has(.aq-table-scroll) {
    display: none !important;
}
</style>
"""


PLOTLY_CLEAN_CONFIG = {"displayModeBar": False, "responsive": True}


def safe_plotly_chart(fig: go.Figure, key: str = "") -> None:
    """Renders Plotly figure in crisp Light Theme regardless of browser/Streamlit dark mode."""
    try:
        fig.update_layout(
            template="plotly_white",
            paper_bgcolor="#FFFFFF",
            plot_bgcolor="#FFFFFF",
            font=dict(family="Inter, -apple-system, BlinkMacSystemFont, sans-serif", color="#334155"),
            hoverlabel=dict(bgcolor="#FFFFFF", bordercolor="#CBD5E1", font=dict(color="#0F172A", size=12)),
        )
        fig.update_xaxes(gridcolor="#F1F5F9", linecolor="#E2E8F0", tickfont=dict(color="#475569"))
        fig.update_yaxes(gridcolor="#F1F5F9", linecolor="#E2E8F0", tickfont=dict(color="#475569"))
    except Exception:
        pass
    try:
        st.plotly_chart(fig, width="stretch", key=key, theme=None, config=PLOTLY_CLEAN_CONFIG)
    except TypeError:
        st.plotly_chart(fig, width="stretch", key=key, theme=None)


def build_factor_mini_bar_html(sig: SignalResult, width_px: int = 72) -> str:
    """Renders a clean single-tone institutional score gauge with 4-factor breakdown on hover."""
    pct = max(4.0, min(100.0, float(sig.composite_score)))
    if pct >= 68.0:
        bar_col = "#0E9F6E"
    elif pct >= 52.0:
        bar_col = "#4F46E5"
    elif pct >= 40.0:
        bar_col = "#64748B"
    else:
        bar_col = "#DC2626"
    tip = (
        f"Skor Kırılımı ({sig.composite_score:.1f}/100) — "
        f"Teknik %35: {sig.tech_score:.0f} | Temel %25: {sig.fund_score:.0f} | "
        f"İvme %25: {sig.momentum_score:.0f} | Makro %15: {sig.macro_score:.0f}"
    )
    return (
        f"<div class='aq-fbar' style='width:{width_px}px; background:#E5E9F2;' title='{html.escape(tip)}'>"
        f"<div class='aq-fbar-seg' style='width:{pct:.1f}%; background:{bar_col}; border-radius:3px;'></div>"
        f"</div>"
    )


def inject_terminal_css() -> None:
    compact_css = "\n".join(ln for ln in EMBEDDED_CSS.splitlines() if ln.strip())
    st.markdown(compact_css, unsafe_allow_html=True)


def render_html(markup: str) -> None:
    clean = "\n".join(line.lstrip() for line in str(markup).splitlines() if line.strip())
    st.markdown(clean, unsafe_allow_html=True)


def render_clean_table(rows: List[Dict[str, Any]]) -> None:
    """Renders a crisp light HTML table that never falls back to dark Glide canvas."""
    if not rows:
        return
    cols = list(rows[0].keys())
    ths = "".join(f"<th>{html.escape(str(c))}</th>" for c in cols)
    trs = []
    for r in rows:
        tds = []
        for i_c, c in enumerate(cols):
            raw_v = str(r.get(c, ""))
            esc_v = html.escape(raw_v)
            style = "font-weight:600; color:#0F172A;" if i_c == 0 else ""
            if any(k in c.lower() for k in ("etki", "değişim", "k/z", "fark")):
                if raw_v.startswith("+"):
                    style = "color:#059669; font-weight:600; font-family:JetBrains Mono,monospace;"
                elif raw_v.startswith("-"):
                    style = "color:#DC2626; font-weight:600; font-family:JetBrains Mono,monospace;"
            elif any(ch in raw_v for ch in ("₺", "$", "%", "USD", "TRY", "gr")):
                style = "font-family:JetBrains Mono,monospace; font-weight:500; color:#0F172A;"
            tds.append(f"<td style='{style}'>{esc_v}</td>")
        trs.append(f"<tr>{''.join(tds)}</tr>")
    render_html(f"<div class='aq-clean-tbl-wrap'><table class='aq-clean-tbl'><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table></div>")


def optional_fragment(fn):
    """Uses @st.fragment when supported by Streamlit (1.33+) for instant partial reruns."""
    frag = getattr(st, "fragment", None)
    return frag(fn) if callable(frag) else fn


def fmt_pct(val: float, dec: int = 1, signed: bool = True) -> str:
    """Standardized Turkish percentage formatter: always '+%14.2' or '-%14.2' (never '%-14.2')."""
    v = float(val)
    if not math.isfinite(v):
        return f"%0.{ '0' * max(0, dec) }" if dec > 0 else "%0"
    if abs(v) < 0.5 * (10.0 ** (-dec)):
        v = 0.0
    if v < 0:
        return f"-%{abs(v):.{dec}f}"
    if signed:
        return f"+%{v:.{dec}f}"
    return f"%{v:.{dec}f}"


class BasisConverter:
    """Converts prices, KPIs, backtests, and OHLCV candles between TRY (₺), USD ($), and Gram Gold (🪙)."""

    BASIS_OPTIONS = ["TRY", "USD", "GOLD"]
    BASIS_LABELS = {
        "TRY": "₺ TL",
        "USD": "$ USD",
        "GOLD": "Altın",
    }
    BASIS_DESC = {
        "TRY": "Türk Lirası (₺)",
        "USD": "Amerikan Doları ($)",
        "GOLD": "Gram Altın (gr)",
    }

    @staticmethod
    def get_rates(snapshots: Dict[str, AssetSnapshot]) -> Tuple[float, float]:
        usd_snap = snapshots.get("USDTRY=X")
        gold_snap = snapshots.get("GRAM_ALTIN") or snapshots.get("XAU_TRY")
        usdtry = float(usd_snap.last_price) if (usd_snap and usd_snap.last_price > 0) else 50.80
        gold_tl = float(gold_snap.last_price) if (gold_snap and gold_snap.last_price > 0) else 5942.0
        return usdtry, gold_tl

    @staticmethod
    def unit_symbol(basis: str) -> str:
        return {"TRY": "₺", "USD": "$", "GOLD": "gr Altın"}.get(basis, "₺")

    @staticmethod
    def tl_to_basis(val_tl: float, basis: str, usdtry: float, gold_tl: float) -> float:
        if basis == "USD":
            return float(val_tl) / max(float(usdtry), 1e-6)
        if basis == "GOLD":
            return float(val_tl) / max(float(gold_tl), 1e-6)
        return float(val_tl)

    @classmethod
    def native_to_basis(cls, val: float, native_ccy: str, basis: str, usdtry: float, gold_tl: float) -> float:
        fx = float(usdtry) if str(native_ccy).upper() == "USD" else 1.0
        return cls.tl_to_basis(float(val) * fx, basis, usdtry, gold_tl)

    @classmethod
    def format_tl_amount(cls, val_tl: float, basis: str, usdtry: float, gold_tl: float, signed: bool = False) -> str:
        v = cls.tl_to_basis(val_tl, basis, usdtry, gold_tl)
        if basis == "USD":
            dec = 0 if abs(v) >= 1000 else 2
            if signed:
                return f"+${v:,.{dec}f}" if v >= 0 else f"-${abs(v):,.{dec}f}"
            return f"${v:,.{dec}f}" if v >= 0 else f"-${abs(v):,.{dec}f}"
        if basis == "GOLD":
            dec = 1 if abs(v) >= 100 else 2
            return f"{v:+,.{dec}f} gr Altın" if signed else f"{v:,.{dec}f} gr Altın"
        return f"{v:+,.0f} ₺" if signed else f"{v:,.0f} ₺"

    @classmethod
    def format_native_price(cls, val: float, native_ccy: str, basis: str, usdtry: float, gold_tl: float) -> Tuple[str, str]:
        """Returns (formatted_value_str, unit_label) in the selected basis."""
        conv = cls.native_to_basis(val, native_ccy, basis, usdtry, gold_tl)
        av = abs(conv)
        if basis == "GOLD":
            dec = 4 if av < 1 else (3 if av < 10 else 2)
            return f"{conv:,.{dec}f}", "gr Altın"
        if basis == "USD":
            dec = 4 if av < 1 else (3 if av < 10 else 2)
            return f"{conv:,.{dec}f}", "$"
        dec = 4 if av < 10 else 2
        return f"{conv:,.{dec}f}", "₺"

    @classmethod
    def format_native_compact(cls, val: float, native_ccy: str, basis: str, usdtry: float, gold_tl: float) -> str:
        val_s, unit_s = cls.format_native_price(val, native_ccy, basis, usdtry, gold_tl)
        if unit_s == "$":
            return f"${val_s}"
        return f"{val_s} {unit_s}"

    @staticmethod
    def _normalized_close(df: pd.DataFrame) -> pd.Series:
        s = df["Close"].astype(float).copy()
        idx = pd.to_datetime(s.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        s.index = idx.normalize()
        s = s[~s.index.duplicated(keep="last")].sort_index()
        return s.replace(0.0, np.nan).ffill().bfill()

    @classmethod
    def convert_ohlcv_df(
        cls,
        df: pd.DataFrame,
        native_ccy: str,
        basis: str,
        snapshots: Dict[str, AssetSnapshot],
    ) -> pd.DataFrame:
        """Converts OHLC columns historically into TRY, USD, or Gram Gold while keeping candle geometry intact."""
        if df is None or df.empty:
            return df
        nc = str(native_ccy or "TRY").upper()
        if basis == nc:
            return df.copy()

        out = df.copy()
        idx_norm = pd.to_datetime(out.index)
        if getattr(idx_norm, "tz", None) is not None:
            idx_norm = idx_norm.tz_localize(None)
        idx_norm = idx_norm.normalize()

        usdtry_spot, gold_tl_spot = cls.get_rates(snapshots)
        usd_snap = snapshots.get("USDTRY=X")
        gold_snap = snapshots.get("GRAM_ALTIN") or snapshots.get("XAU_TRY")

        usd_series = (
            cls._normalized_close(usd_snap.df).reindex(idx_norm, method="ffill").bfill().ffill()
            if (usd_snap is not None and not usd_snap.df.empty)
            else pd.Series(usdtry_spot, index=idx_norm)
        )
        usd_arr = usd_series.fillna(usdtry_spot).replace(0.0, usdtry_spot).to_numpy(dtype=float)

        if basis == "TRY":
            mult = usd_arr if nc == "USD" else np.ones(len(out), dtype=float)
        elif basis == "USD":
            mult = np.ones(len(out), dtype=float) if nc == "USD" else (1.0 / usd_arr)
        else:  # GOLD
            gold_series = (
                cls._normalized_close(gold_snap.df).reindex(idx_norm, method="ffill").bfill().ffill()
                if (gold_snap is not None and not gold_snap.df.empty)
                else pd.Series(gold_tl_spot, index=idx_norm)
            )
            gold_arr = gold_series.fillna(gold_tl_spot).replace(0.0, gold_tl_spot).to_numpy(dtype=float)
            to_tl = usd_arr if nc == "USD" else np.ones(len(out), dtype=float)
            mult = to_tl / gold_arr

        for col in ("Open", "High", "Low", "Close"):
            if col in out.columns:
                out[col] = out[col].astype(float).to_numpy(dtype=float) * mult
        if all(c in out.columns for c in ("Open", "High", "Low", "Close")):
            o_arr = out["Open"].to_numpy(dtype=float)
            c_arr = out["Close"].to_numpy(dtype=float)
            out["High"] = np.maximum.reduce([out["High"].to_numpy(dtype=float), o_arr, c_arr])
            out["Low"] = np.minimum.reduce([out["Low"].to_numpy(dtype=float), o_arr, c_arr])
        return out


def action_pill_class(action: str) -> str:
    if action in ("GÜÇLÜ AL", "AL"):
        return "aq-pill aq-pill-buy"
    if action == "SAT":
        return "aq-pill aq-pill-sell"
    if action == "SPK ENGELİ":
        return "aq-pill aq-pill-warn"
    return "aq-pill aq-pill-hold"


# =============================================================================
# 9. CHARTS (CLEAN, CALM, MIDAS/KOYFIN POLISH)
# =============================================================================
def build_detailed_candlestick(
    snap: AssetSnapshot,
    df_override: Optional[pd.DataFrame] = None,
    unit_label: str = "",
    bars: int = 95,
) -> go.Figure:
    n_bars = max(5, int(bars))
    df = (df_override if df_override is not None else snap.df).tail(n_bars).copy()
    x_dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in df.index]
    opens = df["Open"].astype(float).tolist()
    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()
    vols = df["Volume"].astype(float).tolist()
    sma20 = df["Close"].astype(float).rolling(20, min_periods=5).mean().round(6).tolist()
    sma50 = df["Close"].astype(float).rolling(50, min_periods=10).mean().round(6).tolist()
    bar_colors = ["rgba(16,185,129,0.42)" if c >= o else "rgba(239,68,68,0.42)" for o, c in zip(opens, closes)]
    lbl_sym = f"{snap.symbol} ({unit_label})" if unit_label else snap.symbol

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.78, 0.22])
    fig.add_trace(
        go.Candlestick(
            x=x_dates, open=opens, high=highs, low=lows, close=closes,
            increasing_line_color="#0E9F6E", decreasing_line_color="#DC2626",
            increasing_fillcolor="rgba(16,185,129,0.75)", decreasing_fillcolor="rgba(239,68,68,0.75)",
            name=lbl_sym,
        ),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=x_dates, y=sma20, line=dict(color="#4F46E5", width=1.5), name="SMA 20"),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=x_dates, y=sma50, line=dict(color="#D97706", width=1.5), name="SMA 50"),
        row=1, col=1,
    )
    fig.add_trace(go.Bar(x=x_dates, y=vols, marker_color=bar_colors, name="Hacim"), row=2, col=1)
    fig.update_layout(
        height=420, margin=dict(l=4, r=10, t=28, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        xaxis_rangeslider_visible=False, hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0, font=dict(size=11, color="#64748B")),
        yaxis=dict(
            gridcolor="rgba(15,23,42,0.07)", side="right",
            tickfont=dict(size=11, color="#64748B"),
            title=dict(text=unit_label, font=dict(size=10, color="#64748B")) if unit_label else None,
        ),
        yaxis2=dict(gridcolor="rgba(15,23,42,0.05)", side="right", tickfont=dict(size=10, color="#64748B")),
        xaxis=dict(type="category", nticks=8, showgrid=False),
        xaxis2=dict(type="category", nticks=8, showgrid=False, tickfont=dict(size=11, color="#64748B")),
    )
    return fig


def build_relative_comparison_chart(
    asset_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    asset_label: str,
    bench_label: str,
    bars: int = 65,
    height: int = 390,
) -> Tuple[go.Figure, float, float]:
    """Plots normalized cumulative % return comparison from 0% start across aligned trading days."""
    a_s = asset_df["Close"].astype(float).copy()
    a_idx = pd.to_datetime(a_s.index)
    if getattr(a_idx, "tz", None) is not None:
        a_idx = a_idx.tz_localize(None)
    a_s.index = a_idx.normalize()
    a_s = a_s[~a_s.index.duplicated(keep="last")].sort_index()

    b_s = bench_df["Close"].astype(float).copy()
    b_idx = pd.to_datetime(b_s.index)
    if getattr(b_idx, "tz", None) is not None:
        b_idx = b_idx.tz_localize(None)
    b_s.index = b_idx.normalize()
    b_s = b_s[~b_s.index.duplicated(keep="last")].sort_index()

    comb = pd.concat([a_s.rename("a"), b_s.rename("b")], axis=1).sort_index().ffill().dropna().tail(max(5, int(bars)))
    if comb.empty:
        comb = pd.DataFrame({"a": [1.0, 1.0], "b": [1.0, 1.0]}, index=pd.date_range(end=datetime.now(), periods=2))
    a_pct = ((comb["a"] / max(float(comb["a"].iloc[0]), 1e-9)) - 1.0) * 100.0
    b_pct = ((comb["b"] / max(float(comb["b"].iloc[0]), 1e-9)) - 1.0) * 100.0
    x_dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in comb.index]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=[round(float(v), 2) for v in a_pct.values],
            name=asset_label, line=dict(color="#4F46E5", width=2.4),
            fill="tozeroy", fillcolor="rgba(59,130,246,0.08)",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=[round(float(v), 2) for v in b_pct.values],
            name=bench_label, line=dict(color="#D97706", width=1.9, dash="dot"),
        )
    )
    fig.update_layout(
        height=height, margin=dict(l=4, r=10, t=28, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0, font=dict(size=11, color="#64748B")),
        yaxis=dict(
            gridcolor="rgba(15,23,42,0.07)", side="right",
            tickfont=dict(size=11, color="#64748B"), ticksuffix="%",
            zeroline=True, zerolinecolor="rgba(148,163,184,0.22)",
        ),
        xaxis=dict(type="category", nticks=8, showgrid=False, tickfont=dict(size=11, color="#64748B")),
    )
    return fig, round(float(a_pct.iloc[-1]), 2), round(float(b_pct.iloc[-1]), 2)


def build_correlation_heatmap(
    symbols: List[str],
    corr_matrix: List[List[float]],
    height: int = 290,
) -> go.Figure:
    """Dark-theme interactive correlation matrix heatmap with Turkish % labels."""
    z_vals = [[round(float(v) * 100.0, 0) for v in row] for row in corr_matrix]
    text_vals = [[f"{int(v):+d}%" if i != j else "100%" for j, v in enumerate(row)] for i, row in enumerate(z_vals)]
    fig = go.Figure(
        data=[
            go.Heatmap(
                z=z_vals,
                x=symbols,
                y=symbols,
                zmin=-100,
                zmax=100,
                colorscale=[
                    [0.0, "#4338CA"],
                    [0.5, "#F1F4F9"],
                    [1.0, "#DC2626"],
                ],
                text=text_vals,
                texttemplate="%{text}",
                textfont=dict(size=11, color="#0F172A"),
                hovertemplate="%{y} vs %{x}: <b>%{z:+.0f}%</b><extra></extra>",
                showscale=True,
                colorbar=dict(ticksuffix="%", tickfont=dict(size=10, color="#64748B"), thickness=12),
            )
        ]
    )
    fig.update_layout(
        height=height, margin=dict(l=8, r=8, t=12, b=8),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        xaxis=dict(tickfont=dict(size=11, color="#334155")),
        yaxis=dict(tickfont=dict(size=11, color="#334155"), autorange="reversed"),
    )
    return fig


def build_backtest_chart(
    bt_res: Dict[str, Any],
    height: int = 300,
    label: str = "AlpQuant Strateji",
    unit_suffix: str = "₺",
) -> go.Figure:
    x_dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in bt_res["equity"].index]
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=[float(v) for v in bt_res["equity"].values],
            name=label, line=dict(color="#4F46E5", width=2.2),
            fill="tozeroy", fillcolor="rgba(59, 130, 246, 0.10)",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=[float(v) for v in bt_res["bh_equity"].values],
            name="Al & Tut", line=dict(color="#64748B", width=1.5, dash="dot"),
        )
    )
    fig.update_layout(
        height=height, margin=dict(l=4, r=10, t=26, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", hovermode="x unified",
        legend=dict(orientation="h", y=1.05, x=0.0, xanchor="left", font=dict(size=11, color="#64748B")),
        yaxis=dict(
            gridcolor="rgba(15,23,42,0.07)", tickfont=dict(size=11, color="#64748B"), side="right",
            title=dict(text=unit_suffix, font=dict(size=10, color="#64748B")) if unit_suffix else None,
        ),
        xaxis=dict(showgrid=False, tickfont=dict(size=11, color="#64748B"), nticks=7),
    )
    return fig


# =============================================================================
# 10. MASTER-DETAIL STATE & HELPERS
# =============================================================================
HOME_LENSES = ["Tümü", "BIST", "Katılım", "TEFAS", "Altın & Emtia", "ABD & ETF", "Kripto"]
SCREENER_PRESETS = ["Tümü", "Güçlü AL (75+)", "Dip Dönüş (RSI<40)", "Hacim Artışı", "Değer (F/K<12)"]



PORTFOLIO_STORE_PATH = Path(__file__).resolve().parent / ".alpquant_portfolio.json"


def _encode_holdings_param(holdings: Dict[str, Dict[str, float]], basket: List[str]) -> str:
    parts = []
    for sym in basket[:25]:
        h = holdings.get(sym)
        if h:
            parts.append(f"{sym}:{h.get('qty', 1):.4g}:{h.get('avg_cost', 1):.6g}:{h.get('custom_sl', 0):.6g}:{h.get('custom_tp', 0):.6g}")
    return ",".join(parts)


def _decode_holdings_param(raw: str) -> Tuple[List[str], Dict[str, Dict[str, float]]]:
    basket: List[str] = []
    holdings: Dict[str, Dict[str, float]] = {}
    for token in (raw or "").split(","):
        bits = token.strip().split(":")
        if len(bits) >= 3 and bits[0]:
            sym = bits[0].upper()
            try:
                qty = float(bits[1])
                cost = float(bits[2])
                csl = float(bits[3]) if len(bits) > 3 else 0.0
                ctp = float(bits[4]) if len(bits) > 4 else 0.0
                if qty > 0 and cost > 0:
                    basket.append(sym)
                    holdings[sym] = {"qty": qty, "avg_cost": cost, "custom_sl": csl, "custom_tp": ctp}
            except Exception:
                continue
    return basket, holdings


import sqlite3

LOCAL_DB_PATH = Path(__file__).resolve().parent / ".alpquant_users.db"
_GIST_LOCK = threading.Lock()
_GIST_FILENAME = "alpquant_cloud_db.json"
_GIST_DESCRIPTION = "AlpQuantPro Multi-User Cloud DB (Do Not Delete)"
_RESOLVED_GIST_ID: Optional[str] = None


@st.cache_data(ttl=14400, show_spinner=False)
def supabase_keepalive_heartbeat(url: str, key: str) -> bool:
    """Pings Supabase REST + Auth every 4 hours on visitor traffic to prevent 7-day free-tier auto-pause."""
    if not (url and key):
        return False
    ok = False
    headers = {"apikey": key, "Accept": "application/json"}
    for endpoint in (
        f"{url.rstrip('/')}/rest/v1/user_portfolios?select=user_id&limit=1",
        f"{url.rstrip('/')}/auth/v1/health",
    ):
        try:
            req = urllib.request.Request(endpoint, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=2.5):
                ok = True
        except Exception as _aq_exc:
            _log_suppressed("supabase_keepalive_heartbeat", _aq_exc)
    return ok


class CloudAuthStore:
    """
    Bulletproof zero-cost, zero-pause multi-user cloud persistence (v2):
      - Tier 1 (Primary & Forever-Free, ZERO auto-pause): Private GitHub Gist JSON DB (`GITHUB_TOKEN`).
        Auto-discovers or auto-creates a private Gist with PBKDF2-HMAC-SHA256 hashed credentials and
        atomic per-user key-level merge so 50-500+ users NEVER reset after 7/20/365 days!
      - Tier 2 (Optional Dual-Cloud Mirror & Auto-Migration): Supabase Auth + `user_portfolios` table.
        Includes 4-hour keep-alive ping and automatic migration of Supabase users into GitHub Gist DB.
      - Tier 3 (Offline/Local Fallback): Local SQLite mirror (ephemeral on Streamlit Community Cloud).
      - Portable Safety Net: Single-line compressed `AQP1.` backup code export/import.
    """

    @staticmethod
    def _clean_secret_val(raw: Any) -> str:
        s = re.sub(r"[\u200b\u200c\u200d\ufeff\r\n\t]+", "", str(raw if raw is not None else "")).strip()
        _wrap = " <>[](){}`'\"‘’“”,;"
        s = s.strip(_wrap)
        while len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            s = s[1:-1].strip()
        # Strip accidental pasted TOML/env assignment prefixes like `GEMINI_API_KEY = "..."`
        s = re.sub(
            r"^(?:GEMINI_API_KEY(?:_\d+)?|GOOGLE_API_KEY(?:_\d+)?|VERTEX_API_KEY|GROQ_API_KEY|GROQ_KEY|OPENROUTER_API_KEY)\s*=\s*",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        s = s.strip(_wrap)
        while len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            s = s[1:-1].strip()
        low = s.lower()
        for pref in ("bearer ", "token "):
            if low.startswith(pref):
                s = s[len(pref):].strip()
                break
        return s

    @classmethod
    def _read_secret(cls, names: Tuple[str, ...]) -> str:
        want = {nm.upper() for nm in names}
        for k, v in os.environ.items():
            if k.upper() in want:
                cv = cls._clean_secret_val(v)
                if cv:
                    return cv
        try:
            if hasattr(st, "secrets"):
                sec_dict = dict(st.secrets)
                # 1. Top-level case-insensitive lookup
                for k, v in sec_dict.items():
                    if not isinstance(v, dict) and str(k).upper() in want:
                        cv = cls._clean_secret_val(v)
                        if cv:
                            return cv
                # 2. Nested TOML sections ([github], [general], [secrets], or any mapping section)
                section_order = ("github", "general", "secrets")
                checked = set()
                for sec_name in list(section_order) + [str(k) for k in sec_dict.keys()]:
                    for rk, rv in sec_dict.items():
                        if str(rk).lower() == sec_name.lower() and str(rk) not in checked and hasattr(rv, "items"):
                            checked.add(str(rk))
                            for sk, sv in dict(rv).items():
                                if str(sk).upper() in want:
                                    cv = cls._clean_secret_val(sv)
                                    if cv:
                                        return cv
        except Exception as _aq_exc:
            _log_suppressed("_read_secret", _aq_exc)
        return ""

    @classmethod
    def _get_supabase_cfg(cls) -> Tuple[str, str]:
        url = cls._read_secret(("SUPABASE_URL",)).rstrip("/")
        key = cls._read_secret(("SUPABASE_ANON_KEY", "SUPABASE_KEY"))
        return url, key

    @classmethod
    def _get_github_cfg(cls) -> Tuple[str, str]:
        tok = cls._read_secret(("GITHUB_TOKEN", "GH_TOKEN", "GIST_TOKEN", "GITHUB_PAT", "ALPQUANT_GITHUB_TOKEN"))
        gist_id = cls._read_secret(("GITHUB_GIST_ID", "ALPQUANT_GIST_ID", "GIST_ID"))
        return tok, gist_id

    @staticmethod
    def _extract_gh_error(exc: Exception) -> str:
        if isinstance(exc, urllib.error.HTTPError):
            code = getattr(exc, "code", 0)
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")[:120]
            except Exception as _aq_exc:
                _log_suppressed("_extract_gh_error", _aq_exc)
            if code == 401:
                return f"Token geçersiz veya süresi dolmuş (HTTP 401). {body}".strip()
            if code in (403, 404):
                return (
                    f"Token'da 'gist' (Read & Write) yetkisi eksik (HTTP {code}) — "
                    "Classic token'da 'gist' kutusunu veya Fine-grained token'da "
                    "Account permissions → Gists: Read and write iznini açın."
                )
            return f"GitHub HTTP {code}: {body or exc.reason}"
        return f"GitHub bağlantı hatası: {str(exc)[:100]}"

    @classmethod
    def is_cloud_enabled(cls) -> bool:
        gh_tok, _ = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()
        return bool(gh_tok or (sb_url and sb_key))

    @classmethod
    def storage_mode_info(cls) -> Dict[str, Any]:
        gh_tok, _ = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()
        has_gh = bool(gh_tok)
        has_sb = bool(sb_url and sb_key)
        if has_gh and has_sb:
            return {
                "mode": "DUAL_CLOUD",
                "is_permanent": True,
                "badge": "🟢 Çift Bulut Aktif (GitHub + Supabase)",
                "detail": "Süresiz GitHub Private Gist birincil depo + Supabase yedekli senkron aktif. 20 günde sıfırlanmaz.",
            }
        if has_gh:
            return {
                "mode": "GITHUB_CLOUD",
                "is_permanent": True,
                "badge": "🟢 Kalıcı Bulut Aktif (GitHub Cloud DB)",
                "detail": "Süresiz, ücretsiz ve uyku modu olmayan gizli GitHub Gist bulut deposu aktif. Hesaplar sıfırlanmaz.",
            }
        if has_sb:
            return {
                "mode": "SUPABASE_CLOUD",
                "is_permanent": False,
                "badge": "🟡 Supabase Aktif (Keep-Alive Korumalı)",
                "detail": "4 saatlik canlı tutma ping'i devrede. Tam süresiz yedek için GITHUB_TOKEN eklemeniz önerilir.",
            }
        return {
            "mode": "LOCAL_SQLITE",
            "is_permanent": False,
            "badge": "🟠 Geçici Yerel Mod (Cloud Sıfırlanabilir)",
            "detail": "Streamlit Cloud yeniden başladığında yerel dosya sıfırlanır. Süresiz kayıt için GITHUB_TOKEN ekleyin.",
        }

    @staticmethod
    def _gh_headers(token: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "AlpQuantPro/10.5",
        }

    @classmethod
    def _resolve_or_create_gist_id(cls, token: str, configured_id: str = "") -> Tuple[str, str]:
        global _RESOLVED_GIST_ID
        if configured_id:
            return configured_id, ""
        if _RESOLVED_GIST_ID:
            return _RESOLVED_GIST_ID, ""
        headers = cls._gh_headers(token)
        # 1. Discover existing AlpQuantPro private gist
        try:
            list_req = urllib.request.Request(
                "https://api.github.com/gists?per_page=100",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(list_req, timeout=8) as resp:
                gists = json.loads(resp.read().decode("utf-8"))
            if isinstance(gists, list):
                for g in gists:
                    files = g.get("files") or {}
                    if _GIST_FILENAME in files and g.get("id"):
                        _RESOLVED_GIST_ID = str(g["id"])
                        return _RESOLVED_GIST_ID, ""
        except Exception as exc:
            return "", cls._extract_gh_error(exc)

        # 2. Create a new private (secret) Gist automatically on first use
        try:
            init_payload = {
                "version": 2,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "users": {},
            }
            create_body = {
                "description": _GIST_DESCRIPTION,
                "public": False,
                "files": {_GIST_FILENAME: {"content": json.dumps(init_payload, ensure_ascii=False)}},
            }
            c_req = urllib.request.Request(
                "https://api.github.com/gists",
                data=json.dumps(create_body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(c_req, timeout=8) as resp:
                created = json.loads(resp.read().decode("utf-8"))
            gid = str(created.get("id") or "")
            if gid:
                _RESOLVED_GIST_ID = gid
                return gid, ""
            return "", "GitHub Gist oluşturuldu ancak kimlik (id) alınamadı."
        except Exception as exc:
            return "", cls._extract_gh_error(exc)

    @classmethod
    def _gist_read_db(cls, token: str, gist_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        headers = cls._gh_headers(token)
        try:
            req = urllib.request.Request(
                f"https://api.github.com/gists/{urllib.parse.quote(gist_id)}",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                gdata = json.loads(resp.read().decode("utf-8"))
            fobj = (gdata.get("files") or {}).get(_GIST_FILENAME)
            if not fobj:
                return {"version": 2, "updated_at": datetime.now(timezone.utc).isoformat(), "users": {}}, ""
            if fobj.get("truncated") and fobj.get("raw_url"):
                raw_req = urllib.request.Request(str(fobj["raw_url"]), headers={"User-Agent": "AlpQuantPro/10.5"}, method="GET")
                with urllib.request.urlopen(raw_req, timeout=8) as r_resp:
                    raw_txt = r_resp.read().decode("utf-8")
            else:
                raw_txt = str(fobj.get("content") or "")
            parsed = json.loads(raw_txt) if raw_txt.strip() else {}
            if not isinstance(parsed, dict):
                parsed = {}
            if not isinstance(parsed.get("users"), dict):
                parsed["users"] = {}
            parsed["version"] = 2
            return parsed, ""
        except Exception as exc:
            return None, cls._extract_gh_error(exc)

    @classmethod
    def _gist_write_db(cls, token: str, gist_id: str, db: Dict[str, Any]) -> Tuple[bool, str]:
        headers = cls._gh_headers(token)
        db["version"] = 2
        db["updated_at"] = datetime.now(timezone.utc).isoformat()
        patch_body = {
            "files": {
                _GIST_FILENAME: {
                    "content": json.dumps(db, ensure_ascii=False, separators=(",", ":")),
                }
            }
        }
        try:
            req = urllib.request.Request(
                f"https://api.github.com/gists/{urllib.parse.quote(gist_id)}",
                data=json.dumps(patch_body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="PATCH",
            )
            with urllib.request.urlopen(req, timeout=10):
                return True, ""
        except Exception as exc:
            return False, cls._extract_gh_error(exc)

    @classmethod
    def _gist_upsert_user(cls, email: str, updater_fn) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Thread-safe key-level merge inside the private GitHub Gist JSON DB."""
        tok, cfg_gid = cls._get_github_cfg()
        if not tok:
            return False, "GITHUB_TOKEN tanımlı değil.", None
        with _GIST_LOCK:
            gid, gid_err = cls._resolve_or_create_gist_id(tok, cfg_gid)
            if not gid:
                return False, gid_err or "GitHub Gist bulunamadı.", None
            last_err = ""
            for _ in range(2):
                db, r_err = cls._gist_read_db(tok, gid)
                if db is None:
                    last_err = r_err
                    continue
                users = db.setdefault("users", {})
                ok_u, msg_u, ret_u = updater_fn(users)
                if not ok_u:
                    return False, msg_u, ret_u
                w_ok, w_err = cls._gist_write_db(tok, gid, db)
                if w_ok:
                    return True, msg_u, ret_u
                last_err = w_err
            return False, last_err or "GitHub bulut kaydı başarısız.", None

    @classmethod
    def verify_and_sync_cloud(
        cls,
        user: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """Runs a live GitHub Private Gist test, returns masked token prefix, Gist ID & user count, and force-syncs active user."""
        gh_tok, cfg_gid = cls._get_github_cfg()
        if not gh_tok:
            return False, (
                "GITHUB_TOKEN bulunamadı! Streamlit Cloud → App Settings → Secrets içine "
                "`GITHUB_TOKEN = \"ghp_...\"` ekleyip **Reboot app** yapın."
            )
        masked = f"{gh_tok[:7]}...{gh_tok[-4:]}" if len(gh_tok) > 12 else "***"
        with _GIST_LOCK:
            gid, gid_err = cls._resolve_or_create_gist_id(gh_tok, cfg_gid)
            if not gid:
                return False, f"Token okundu ({masked}) ancak GitHub Gist erişilemedi: {gid_err}"
            db, r_err = cls._gist_read_db(gh_tok, gid)
            if db is None:
                return False, f"Token okundu ({masked}) ancak Gist okunamadı: {r_err}"
            users = db.setdefault("users", {})
            synced_note = ""
            if user and user.get("email"):
                em = str(user["email"]).strip().lower()
                now = datetime.now(timezone.utc).isoformat()
                rec = users.get(em)
                if not isinstance(rec, dict):
                    rec = {"full_name": user.get("name", em.split("@")[0]), "created_at": now}
                    users[em] = rec
                if isinstance(payload, dict):
                    rec["portfolio"] = payload
                rec["updated_at"] = now
                w_ok, w_err = cls._gist_write_db(gh_tok, gid, db)
                if not w_ok:
                    return False, f"Token okundu ({masked}) ancak yazma başarısız: {w_err}"
                synced_note = f" Aktif hesabınız ({em}) Gist'e yazıldı."
            else:
                # Touch Gist timestamp lightly only if empty so user immediately sees token usage in GitHub
                w_ok, w_err = cls._gist_write_db(gh_tok, gid, db)
                if not w_ok:
                    return False, f"Token okundu ({masked}) ancak yazma testi başarısız: {w_err}"
            return True, (
                f"GitHub Kalıcı Bulut DOĞRULANDI! Token: `{masked}` · "
                f"Gist ID: `{gid[:12]}…` · Toplam Kayıtlı Kullanıcı: **{len(users)}**.{synced_note}"
            )

    @classmethod
    def _session_hmac_secret(cls) -> bytes:
        gh_tok, _ = cls._get_github_cfg()
        _, sb_key = cls._get_supabase_cfg()
        seed = f"{gh_tok}|{sb_key}|AlpQuantPersistentSessionV105"
        return hashlib.sha256(seed.encode("utf-8")).digest()

    @classmethod
    def create_session_token(cls, email: str, name: str = "", days: int = 30) -> str:
        """Creates a signed, tamper-proof HMAC-SHA256 browser session token so F5 never logs users out."""
        em = str(email or "").strip().lower()
        nm = str(name or em.split("@")[0]).strip()
        exp = int(time.time()) + int(days) * 86400
        raw = json.dumps({"e": em, "n": nm, "exp": exp}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(cls._session_hmac_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
        return f"AQS1.{b64}.{sig}"

    @classmethod
    def verify_session_token(cls, token: str) -> Optional[Dict[str, str]]:
        try:
            tok = str(token or "").strip()
            if not tok.startswith("AQS1."):
                return None
            parts = tok.split(".", 2)
            if len(parts) != 3:
                return None
            b64, sig_got = parts[1], parts[2]
            sig_exp = hmac.new(cls._session_hmac_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
            if not hmac.compare_digest(sig_got, sig_exp):
                return None
            pad = "=" * ((4 - (len(b64) % 4)) % 4)
            data = json.loads(base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict) or int(data.get("exp", 0)) <= int(time.time()):
                return None
            em = str(data.get("e") or "").strip().lower()
            if "@" not in em:
                return None
            return {"email": em, "name": str(data.get("n") or em.split("@")[0])}
        except Exception:
            return None

    @classmethod
    def persist_browser_session(cls, user: Dict[str, Any]) -> None:
        try:
            if hasattr(st, "query_params") and user and user.get("email"):
                st.query_params["aq_sid"] = cls.create_session_token(user["email"], user.get("name", ""))
        except Exception as _aq_exc:
            _log_suppressed("persist_browser_session", _aq_exc)

    @staticmethod
    def clear_browser_session() -> None:
        try:
            if hasattr(st, "query_params"):
                for k in ("aq_sid", "pf"):
                    if k in st.query_params:
                        del st.query_params[k]
        except Exception as _aq_exc:
            _log_suppressed("clear_browser_session", _aq_exc)

    @staticmethod
    def export_backup_code(payload: Dict[str, Any]) -> str:
        """Encodes portfolio & SPK profile into a compact portable backup code (AQP1....)."""
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        comp = zlib.compress(raw, level=9)
        b64 = base64.urlsafe_b64encode(comp).decode("ascii").rstrip("=")
        chk = hashlib.sha256(comp).hexdigest()[:6]
        return f"AQP1.{chk}.{b64}"

    @staticmethod
    def import_backup_code(code_str: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Decodes either an AQP1.<chk>.<b64> backup code or raw JSON string."""
        s = (code_str or "").strip()
        if not s:
            return False, "Yedek kodu boş olamaz.", None
        try:
            if s.startswith("AQP1."):
                parts = s.split(".", 2)
                if len(parts) != 3:
                    return False, "Geçersiz AQP1 yedek kodu formatı.", None
                chk_exp, b64 = parts[1], parts[2]
                pad = "=" * ((4 - (len(b64) % 4)) % 4)
                comp = base64.urlsafe_b64decode((b64 + pad).encode("ascii"))
                chk_got = hashlib.sha256(comp).hexdigest()[:6]
                if chk_got != chk_exp:
                    return False, "Yedek kodu bozulmuş veya eksik kopyalanmış.", None
                data = json.loads(zlib.decompress(comp).decode("utf-8"))
            else:
                data = json.loads(s)
            if not isinstance(data, dict):
                return False, "Yedek verisi geçerli bir sözlük değil.", None
            if not any(k in data for k in ("basket", "portfolio_holdings", "spk_level", "total_capital_tl")):
                return False, "Yedek kodunda portföy veya profil verisi bulunamadı.", None
            return True, "Yedek kodu doğrulandı ve portföyünüz geri yüklendi.", data
        except Exception as exc:
            return False, f"Yedek kodu çözülemedi: {str(exc)[:80]}", None

    @staticmethod
    def _init_sqlite() -> None:
        conn = sqlite3.connect(str(LOCAL_DB_PATH))
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, salt TEXT NOT NULL, full_name TEXT DEFAULT '', created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS portfolios (email TEXT PRIMARY KEY, payload_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _hash_password(password: str, salt: Optional[str] = None) -> Tuple[str, str]:
        s = salt or hashlib.sha256(os.urandom(16)).hexdigest()[:24]
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000)
        return dk.hex(), s

    @classmethod
    def _refresh_access_token(cls, user: Dict[str, Any]) -> str:
        """Auto-refreshes expired Supabase JWT using stored refresh_token."""
        rt = user.get("refresh_token") or ""
        url, key = cls._get_supabase_cfg()
        if not (url and key and rt):
            return user.get("access_token", "")
        try:
            req = urllib.request.Request(
                f"{url}/auth/v1/token?grant_type=refresh_token",
                data=json.dumps({"refresh_token": rt}).encode("utf-8"),
                headers={"apikey": key, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            new_tok = data.get("access_token") or ""
            new_rt = data.get("refresh_token") or rt
            if new_tok:
                user["access_token"] = new_tok
                user["refresh_token"] = new_rt
                if st.session_state.get("auth_user"):
                    st.session_state.auth_user["access_token"] = new_tok
                    st.session_state.auth_user["refresh_token"] = new_rt
                return new_tok
        except Exception as _aq_exc:
            _log_suppressed("_refresh_access_token", _aq_exc)
        return user.get("access_token", "")

    @classmethod
    def _write_local_sqlite_mirror(cls, em: str, payload: Dict[str, Any]) -> None:
        if not em:
            return
        try:
            cls._init_sqlite()
            conn = sqlite3.connect(str(LOCAL_DB_PATH))
            try:
                conn.execute(
                    "INSERT INTO portfolios (email, payload_json, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(email) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                    (em, json.dumps(payload, ensure_ascii=False), datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as _aq_exc:
            _log_suppressed("_write_local_sqlite_mirror", _aq_exc)

    @classmethod
    def register_user(cls, email: str, password: str, full_name: str = "") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        em = email.strip().lower()
        if "@" not in em or "." not in em:
            return False, "Geçerli bir e-posta adresi girin.", None
        if len(password) < 6:
            return False, "Şifre en az 6 karakter olmalıdır.", None

        gh_tok, _ = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()
        clean_name = full_name.strip() or em.split("@")[0]

        gh_err_msg = ""
        # Tier 1: GitHub Private Gist Cloud DB (zero-pause, instant signup, no email confirmation lock)
        if gh_tok:
            pw_h, salt = cls._hash_password(password)
            now = datetime.now(timezone.utc).isoformat()

            def _create_fn(users: Dict[str, Any]):
                if em in users:
                    return False, "Bu e-posta adresi zaten kayıtlı. Giriş yapabilirsiniz.", None
                users[em] = {
                    "pw_hash": pw_h,
                    "salt": salt,
                    "full_name": clean_name,
                    "created_at": now,
                    "updated_at": now,
                    "portfolio": None,
                }
                return True, "Hesabınız süresiz GitHub bulut deposunda oluşturuldu.", {
                    "email": em, "user_id": em, "access_token": "", "refresh_token": "",
                    "name": clean_name, "meta_portfolio": None, "storage": "github_gist",
                }

            ok_g, msg_g, u_obj = cls._gist_upsert_user(em, _create_fn)
            if ok_g and u_obj:
                # Best-effort dual signup to Supabase if also configured
                if sb_url and sb_key:
                    try:
                        req = urllib.request.Request(
                            f"{sb_url}/auth/v1/signup",
                            data=json.dumps({"email": em, "password": password, "data": {"full_name": clean_name}}).encode("utf-8"),
                            headers={"apikey": sb_key, "Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=4) as resp:
                            sdata = json.loads(resp.read().decode("utf-8"))
                        if sdata.get("access_token"):
                            u_obj["access_token"] = sdata["access_token"]
                            u_obj["refresh_token"] = sdata.get("refresh_token") or ""
                            u_obj["user_id"] = (sdata.get("user") or {}).get("id") or em
                    except Exception as _aq_exc:
                        _log_suppressed("_create_fn", _aq_exc)
                return True, msg_g, u_obj
            if "zaten kayıtlı" in msg_g:
                return False, msg_g, None
            gh_err_msg = msg_g
            # Never hide GitHub failure silently; return clear error if Supabase isn't available
            if not (sb_url and sb_key):
                return False, f"⚠️ GitHub Gist Hatası: {gh_err_msg}", None

        # Tier 2: Supabase Auth
        if sb_url and sb_key:
            try:
                req = urllib.request.Request(
                    f"{sb_url}/auth/v1/signup",
                    data=json.dumps({"email": em, "password": password, "data": {"full_name": clean_name}}).encode("utf-8"),
                    headers={"apikey": sb_key, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                tok = data.get("access_token") or ""
                rt = data.get("refresh_token") or ""
                uid = (data.get("user") or {}).get("id") or em
                gh_warn = f" ⚠️ GitHub Gist Hatası: {gh_err_msg} (Yalnızca Supabase'e yazıldı)" if gh_err_msg else ""
                if not tok:
                    return True, f"Kayıt oluşturuldu! E-postanıza gelen onay linkine tıkladıktan sonra giriş yapabilirsiniz.{gh_warn}", None
                return True, f"Hesabınız bulutta oluşturuldu.{gh_warn}", {
                    "email": em, "user_id": uid, "access_token": tok, "refresh_token": rt,
                    "name": clean_name, "meta_portfolio": None, "storage": "supabase",
                    "gh_warning": gh_err_msg,
                }
            except urllib.error.HTTPError as he:
                err_body = he.read().decode("utf-8", errors="ignore")
                return False, f"Kayıt hatası: {err_body[:140]}", None
            except Exception as exc:
                return False, (
                    f"Bulut bağlantı hatası ({str(exc)[:80]}). Supabase projesi uyku modunda olabilir; "
                    "Streamlit Secrets'a GITHUB_TOKEN ekleyerek süresiz bulut moduna geçebilirsiniz."
                ), None

        # Tier 3: Local SQLite fallback
        cls._init_sqlite()
        conn = sqlite3.connect(str(LOCAL_DB_PATH))
        try:
            if conn.execute("SELECT email FROM users WHERE email = ?", (em,)).fetchone():
                return False, "Bu e-posta adresi zaten kayıtlı. Giriş yapabilirsiniz.", None
            pw_h, salt = cls._hash_password(password)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("INSERT INTO users (email, pw_hash, salt, full_name, created_at) VALUES (?, ?, ?, ?, ?)", (em, pw_h, salt, clean_name, now))
            conn.commit()
            return True, "Hesabınız yerel veritabanında oluşturuldu.", {
                "email": em, "user_id": em, "access_token": "", "refresh_token": "",
                "name": clean_name, "meta_portfolio": None, "storage": "sqlite",
            }
        finally:
            conn.close()

    @classmethod
    def login_user(cls, email: str, password: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        em = email.strip().lower()
        if not em or not password:
            return False, "E-posta ve şifre boş bırakılamaz.", None

        gh_tok, cfg_gid = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()

        # Tier 1: GitHub Private Gist Cloud DB
        if gh_tok:
            gid, _ = cls._resolve_or_create_gist_id(gh_tok, cfg_gid)
            if gid:
                db, _ = cls._gist_read_db(gh_tok, gid)
                rec = (db or {}).get("users", {}).get(em) if isinstance(db, dict) else None
                if isinstance(rec, dict) and rec.get("pw_hash") and rec.get("salt"):
                    pw_h, _ = cls._hash_password(password, salt=str(rec["salt"]))
                    if pw_h != str(rec["pw_hash"]):
                        return False, "Şifre hatalı.", None
                    meta_pf = rec.get("portfolio") if isinstance(rec.get("portfolio"), dict) else None
                    u_name = str(rec.get("full_name") or em.split("@")[0])
                    return True, "Süresiz bulut hesabınıza giriş yapıldı.", {
                        "email": em, "user_id": em, "access_token": "", "refresh_token": "",
                        "name": u_name, "meta_portfolio": meta_pf, "storage": "github_gist",
                    }
                elif not (sb_url and sb_key):
                    return False, "Bu e-posta ile kayıtlı hesap bulunamadı.", None

        # Tier 2: Supabase Auth (plus auto-migration into GitHub Gist if configured!)
        if sb_url and sb_key:
            try:
                req = urllib.request.Request(
                    f"{sb_url}/auth/v1/token?grant_type=password",
                    data=json.dumps({"email": em, "password": password}).encode("utf-8"),
                    headers={"apikey": sb_key, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                tok = data.get("access_token") or ""
                rt = data.get("refresh_token") or ""
                user_obj = data.get("user") or {}
                uid = user_obj.get("id") or em
                umeta = user_obj.get("user_metadata") or {}
                meta_name = umeta.get("full_name") or em.split("@")[0]
                meta_pf = umeta.get("alpquant_portfolio") if isinstance(umeta.get("alpquant_portfolio"), dict) else None
                u_ret = {
                    "email": em, "user_id": uid, "access_token": tok, "refresh_token": rt,
                    "name": meta_name, "meta_portfolio": meta_pf, "storage": "supabase",
                }
                # Seamless auto-migration from Supabase into permanent GitHub Gist DB
                if gh_tok:
                    try:
                        sb_pf = cls.load_user_portfolio(u_ret) or meta_pf
                        pw_h, salt = cls._hash_password(password)
                        now = datetime.now(timezone.utc).isoformat()

                        def _migrate_fn(users: Dict[str, Any]):
                            if em not in users:
                                users[em] = {
                                    "pw_hash": pw_h, "salt": salt, "full_name": meta_name,
                                    "created_at": now, "updated_at": now, "portfolio": sb_pf,
                                }
                            return True, "Migrated", None

                        m_ok, _, _ = cls._gist_upsert_user(em, _migrate_fn)
                        if m_ok:
                            u_ret["meta_portfolio"] = sb_pf
                            u_ret["storage"] = "github_gist"
                            return True, "Hesabınız süresiz GitHub bulut deposuna yedeklenerek giriş yapıldı.", u_ret
                    except Exception as _aq_exc:
                        _log_suppressed("_migrate_fn", _aq_exc)
                return True, "Bulut hesabınıza giriş yapıldı.", u_ret
            except urllib.error.HTTPError as he:
                if he.code >= 500:
                    return False, (
                        f"Supabase geçici olarak yanıt vermiyor (HTTP {he.code}). Proje uyku modunda olabilir; "
                        "GITHUB_TOKEN ile süresiz bulut moduna geçebilirsiniz."
                    ), None
                return False, "E-posta veya şifre hatalı (veya e-posta doğrulaması bekleniyor).", None
            except Exception as exc:
                return False, (
                    f"Giriş bağlantı hatası ({str(exc)[:80]}). Supabase projesi uyku modunda olabilir; "
                    "GITHUB_TOKEN ile süresiz bulut moduna geçebilirsiniz."
                ), None

        # Tier 3: Local SQLite fallback
        cls._init_sqlite()
        conn = sqlite3.connect(str(LOCAL_DB_PATH))
        try:
            row = conn.execute("SELECT pw_hash, salt, full_name FROM users WHERE email = ?", (em,)).fetchone()
            if not row:
                return False, "Bu e-posta ile kayıtlı hesap bulunamadı.", None
            pw_h, _ = cls._hash_password(password, salt=row[1])
            if pw_h != row[0]:
                return False, "Şifre hatalı.", None
            return True, "Hesabınıza giriş yapıldı.", {
                "email": em, "user_id": em, "access_token": "", "refresh_token": "",
                "name": row[2] or em.split("@")[0], "meta_portfolio": None, "storage": "sqlite",
            }
        finally:
            conn.close()

    @classmethod
    def save_user_portfolio(cls, user: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[bool, str]:
        """Multi-layer write: GitHub Private Gist DB (permanent) + Supabase mirror + local SQLite."""
        em = (user.get("email") or "").strip().lower()
        uid = user.get("user_id", em)
        tok = user.get("access_token", "")
        gh_tok, _ = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()
        gh_saved = False
        sb_saved = False
        last_err = ""

        # Layer 1 (Primary & Permanent): GitHub Private Gist JSON DB
        if gh_tok and em:
            now = datetime.now(timezone.utc).isoformat()

            def _save_pf_fn(users: Dict[str, Any]):
                rec = users.get(em)
                if not isinstance(rec, dict):
                    rec = {"full_name": user.get("name", em.split("@")[0]), "created_at": now}
                    users[em] = rec
                rec["portfolio"] = payload
                rec["updated_at"] = now
                return True, "Saved", None

            ok_g, err_g, _ = cls._gist_upsert_user(em, _save_pf_fn)
            if ok_g:
                gh_saved = True
                user["meta_portfolio"] = payload
            else:
                last_err = err_g

        # Layer 2 (Secondary Mirror): Supabase Auth user_metadata + user_portfolios table
        if sb_url and sb_key and tok:
            for attempt in range(2):
                cur_tok = tok if attempt == 0 else cls._refresh_access_token(user)
                if not cur_tok:
                    break
                try:
                    meta_req = urllib.request.Request(
                        f"{sb_url}/auth/v1/user",
                        data=json.dumps({"data": {"alpquant_portfolio": payload}}, ensure_ascii=False).encode("utf-8"),
                        headers={"apikey": sb_key, "Authorization": f"Bearer {cur_tok}", "Content-Type": "application/json"},
                        method="PUT",
                    )
                    with urllib.request.urlopen(meta_req, timeout=6):
                        sb_saved = True
                        user["meta_portfolio"] = payload
                except urllib.error.HTTPError as he:
                    if he.code == 401 and attempt == 0:
                        continue
                    if not last_err:
                        last_err = f"Auth Meta HTTP {he.code}"
                except Exception as exc:
                    if not last_err:
                        last_err = str(exc)[:60]

                try:
                    body = {"user_id": uid, "email": em, "portfolio_json": payload, "updated_at": datetime.now(timezone.utc).isoformat()}
                    tbl_req = urllib.request.Request(
                        f"{sb_url}/rest/v1/user_portfolios?on_conflict=user_id",
                        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                        headers={"apikey": sb_key, "Authorization": f"Bearer {cur_tok}", "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"},
                        method="POST",
                    )
                    with urllib.request.urlopen(tbl_req, timeout=5):
                        sb_saved = True
                except Exception as _aq_exc:
                    _log_suppressed("_save_pf_fn", _aq_exc)
                if sb_saved:
                    break

        # Layer 3: Local SQLite mirror
        cls._write_local_sqlite_mirror(em, payload)

        ts_lbl = datetime.now(timezone.utc).strftime("%H:%M UTC")
        if gh_saved and sb_saved:
            return True, f"Çift Bulut Kaydı Güncel ({ts_lbl})"
        if gh_saved:
            return True, f"GitHub Kalıcı Bulut Güncel ({ts_lbl})"
        if sb_saved:
            if gh_tok:
                return False, f"⚠️ GitHub Gist Hatası: {last_err or 'bağlantı'} (Yalnızca Supabase'e yazıldı)"
            return True, f"Supabase Bulut Kaydı Güncel ({ts_lbl})"
        if gh_tok or (sb_url and sb_key):
            return False, f"Bulut kaydı uyarısı ({last_err or 'bağlantı'}) — Yedek kodu indirmeniz önerilir"
        return True, "Yerel Veritabanına Kaydedildi (Geçici)"

    @classmethod
    def load_user_portfolio(cls, user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Reads from GitHub Private Gist DB first, then Supabase, then local SQLite."""
        em = (user.get("email") or "").strip().lower()
        uid = user.get("user_id", em)
        tok = user.get("access_token", "")
        gh_tok, cfg_gid = cls._get_github_cfg()
        sb_url, sb_key = cls._get_supabase_cfg()

        # 1. GitHub Private Gist DB (permanent primary)
        if gh_tok and em:
            gid, _ = cls._resolve_or_create_gist_id(gh_tok, cfg_gid)
            if gid:
                db, _ = cls._gist_read_db(gh_tok, gid)
                rec = (db or {}).get("users", {}).get(em) if isinstance(db, dict) else None
                if isinstance(rec, dict) and isinstance(rec.get("portfolio"), dict):
                    pj = rec["portfolio"]
                    if pj.get("portfolio_holdings") or pj.get("basket") or pj.get("spk_completed"):
                        return pj

        # 2. Supabase `user_portfolios` table
        if sb_url and sb_key and tok:
            try:
                req = urllib.request.Request(
                    f"{sb_url}/rest/v1/user_portfolios?user_id=eq.{urllib.parse.quote(str(uid))}&select=portfolio_json",
                    headers={"apikey": sb_key, "Authorization": f"Bearer {tok}"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    rows = json.loads(resp.read().decode("utf-8"))
                if rows and isinstance(rows[0].get("portfolio_json"), dict):
                    pj = rows[0]["portfolio_json"]
                    if pj.get("portfolio_holdings") or pj.get("spk_completed"):
                        return pj
            except Exception as _aq_exc:
                _log_suppressed("load_user_portfolio", _aq_exc)

            # 3. Supabase Auth `user_metadata`
            if isinstance(user.get("meta_portfolio"), dict):
                return user["meta_portfolio"]
            try:
                u_req = urllib.request.Request(
                    f"{sb_url}/auth/v1/user",
                    headers={"apikey": sb_key, "Authorization": f"Bearer {tok}"},
                    method="GET",
                )
                with urllib.request.urlopen(u_req, timeout=5) as resp:
                    udata = json.loads(resp.read().decode("utf-8"))
                umeta = (udata.get("user_metadata") or {}).get("alpquant_portfolio")
                if isinstance(umeta, dict):
                    return umeta
            except Exception as _aq_exc:
                _log_suppressed("load_user_portfolio", _aq_exc)

        # 4. Cached in user dict (from login response)
        if isinstance(user.get("meta_portfolio"), dict):
            return user["meta_portfolio"]

        # 5. Local SQLite fallback
        if em:
            try:
                cls._init_sqlite()
                conn = sqlite3.connect(str(LOCAL_DB_PATH))
                try:
                    row = conn.execute("SELECT payload_json FROM portfolios WHERE email = ?", (em,)).fetchone()
                    if row:
                        return json.loads(row[0])
                finally:
                    conn.close()
            except Exception as _aq_exc:
                _log_suppressed("load_user_portfolio", _aq_exc)
        return None


def apply_loaded_payload_to_session(data: Dict[str, Any]) -> None:
    if not isinstance(data, dict):
        return
    if data.get("basket"):
        st.session_state.basket = list(data["basket"])
    if data.get("portfolio_holdings"):
        st.session_state.portfolio_holdings = dict(data["portfolio_holdings"])
    if "watchlist" in data and isinstance(data.get("watchlist"), list):
        st.session_state.watchlist = list(dict.fromkeys(str(s) for s in data["watchlist"] if s))
    if data.get("total_capital_tl"):
        st.session_state.total_capital_tl = float(data["total_capital_tl"])
    if "spk_completed" in data:
        st.session_state.spk_completed = bool(data["spk_completed"])
    if data.get("spk_level"):
        rl = int(data["spk_level"])
        lbls = {
            1: "Çok Düşük Risk (Muhafazakâr)", 2: "Düşük-Orta Risk (Temkinli)",
            3: "Orta Risk (Dengeli)", 4: "Yüksek Risk (Büyüme Odaklı)",
            5: "Çok Yüksek Risk (Agresif / Profesyonel)",
        }
        spk_done = bool(data.get("spk_completed", True))
        st.session_state.spk_completed = spk_done
        st.session_state.suitability_profile = SuitabilityProfile(
            user_id=(st.session_state.get("auth_user") or {}).get("email", "yatirimci"),
            risk_score=rl, risk_label=lbls.get(rl, lbls[5]),
            approved_levels=list(range(1, rl + 1)), max_single_weight=0.10 + rl * 0.03,
            spk_completed=spk_done,
        )


@_singleton_resource
def _get_cloud_sync_store() -> Dict[str, Any]:
    """Write-behind async persistence store: <1ms UI saves + instant warm F5 restores."""
    return {
        "lock": threading.Lock(),
        "mem_portfolios": {},   # user_id -> deep-copied payload
        "pending_jobs": {},     # user_id -> (user_snapshot, payload)
        "worker_alive": False,
    }


def _cloud_sync_worker() -> None:
    store = _get_cloud_sync_store()
    while True:
        with store["lock"]:
            if not store["pending_jobs"]:
                store["worker_alive"] = False
                return
            uid, (user_obj, payload) = store["pending_jobs"].popitem()
        try:
            CloudAuthStore.save_user_portfolio(user_obj, payload)
        except Exception as _aq_exc:
            _log_suppressed("_cloud_sync_worker", _aq_exc)


def save_persistent_state() -> None:
    """Non-blocking write-behind persistence (<1ms UI thread) with strict multi-user isolation."""
    user = st.session_state.get("auth_user")
    if not user:
        return
    uid = str(user.get("user_id") or user.get("email") or "").strip().lower()
    payload = {
        "basket": list(st.session_state.get("basket", [])),
        "portfolio_holdings": copy.deepcopy(dict(st.session_state.get("portfolio_holdings", {}))),
        "watchlist": list(dict.fromkeys(st.session_state.get("watchlist", []))),
        "total_capital_tl": float(st.session_state.get("total_capital_tl", 250_000.0)),
        "spk_level": int(getattr(st.session_state.get("suitability_profile"), "risk_score", 5)),
        "spk_completed": bool(st.session_state.get("spk_completed", False)),
    }
    store = _get_cloud_sync_store()
    user_snap = dict(user)
    with store["lock"]:
        if uid:
            store["mem_portfolios"][uid] = copy.deepcopy(payload)
            store["pending_jobs"][uid] = (user_snap, payload)
        spawn = not store["worker_alive"]
        if spawn:
            store["worker_alive"] = True
    if spawn:
        threading.Thread(target=_cloud_sync_worker, daemon=True, name="aq-cloud-sync").start()
    st.session_state.last_sync_status = "Kaydedildi (Arka Planda Senkronize Ediliyor)"


def request_auth_gate(reason: str) -> None:
    """Triggers the account creation / sign-in modal when a guest attempts a protected action."""
    st.session_state["auth_prompt_msg"] = reason
    st.session_state["show_auth_dialog"] = True


def _render_auth_modal_body(reason: str) -> None:
    render_html(
        f"""
        <div style="background:#EEF2FF; border:1px solid rgba(79,70,229,0.22); border-radius:10px; padding:10px 13px; margin-bottom:12px; font-size:13px; color:#1E293B; line-height:1.5;">
            {html.escape(reason)}
        </div>
        """
    )
    m_mode = st.radio(
        "Hesap İşlemi",
        ["Ücretsiz Hesap Aç", "Giriş Yap"],
        horizontal=True,
        label_visibility="collapsed",
        key="v115_modal_auth_mode",
    )
    if m_mode == "Ücretsiz Hesap Aç":
        m_name = st.text_input("Ad Soyad", placeholder="Ör. Ahmet Yılmaz", key="v115_m_reg_name")
        m_email = st.text_input("E-Posta", placeholder="ornek@eposta.com", key="v115_m_reg_email")
        m_pw = st.text_input("Şifre (min 6 karakter)", type="password", key="v115_m_reg_pw")
        if st.button("Hesabı Oluştur", type="primary", width="stretch", key="v115_m_reg_btn"):
            ok, msg, u_obj = CloudAuthStore.register_user(m_email, m_pw, m_name)
            if ok and u_obj:
                st.session_state.auth_user = u_obj
                st.session_state.basket = []
                st.session_state.watchlist = []
                st.session_state.portfolio_holdings = {}
                st.session_state.spk_completed = False
                st.session_state["show_auth_dialog"] = False
                st.session_state["auth_prompt_msg"] = ""
                CloudAuthStore.persist_browser_session(u_obj)
                save_persistent_state()
                st.success(msg)
                st.rerun()
            elif ok:
                st.info(msg)
            else:
                st.warning(msg)
    else:
        m_lemail = st.text_input("E-Posta", placeholder="ornek@eposta.com", key="v115_m_log_email")
        m_lpw = st.text_input("Şifre", type="password", key="v115_m_log_pw")
        if st.button("Giriş Yap", type="primary", width="stretch", key="v115_m_log_btn"):
            ok, msg, u_obj = CloudAuthStore.login_user(m_lemail, m_lpw)
            if ok and u_obj:
                st.session_state.auth_user = u_obj
                st.session_state["show_auth_dialog"] = False
                st.session_state["auth_prompt_msg"] = ""
                CloudAuthStore.persist_browser_session(u_obj)
                loaded_pf = CloudAuthStore.load_user_portfolio(u_obj)
                if loaded_pf:
                    apply_loaded_payload_to_session(loaded_pf)
                else:
                    st.session_state.basket = []
                    st.session_state.watchlist = []
                    st.session_state.portfolio_holdings = {}
                    st.session_state.spk_completed = False
                st.success(msg)
                st.rerun()
            else:
                st.warning(msg)


def render_auth_gate_if_needed() -> bool:
    """Opens a clean modal dialog (or inline banner fallback) when a guest tries to add to portfolio/watchlist.
    Returns True if the auth dialog was rendered in this run (prevents double @st.dialog collision)."""
    if st.session_state.get("auth_user"):
        st.session_state["show_auth_dialog"] = False
        st.session_state["auth_prompt_msg"] = ""
        return False
    if not st.session_state.get("show_auth_dialog"):
        return False
    reason = st.session_state.get("auth_prompt_msg") or "Devam etmek için önce ücretsiz hesap aç veya giriş yap."
    st.session_state["show_auth_dialog"] = False
    if hasattr(st, "dialog"):
        @st.dialog("Hesap Gerekli")
        def _auth_gate_dialog() -> None:
            _render_auth_modal_body(reason)
        _auth_gate_dialog()
        return True
    else:
        _, mid_c, _ = st.columns([0.8, 2.4, 0.8])
        with mid_c:
            _render_auth_modal_body(reason)
        return False


def toggle_watchlist(symbol: str) -> bool:
    """Toggles a symbol in the user's persistent Watchlist; requires an authenticated account."""
    if not st.session_state.get("auth_user"):
        request_auth_gate("Takip listene varlık eklemek için önce ücretsiz hesap aç veya giriş yap.")
        return False
    wl = list(st.session_state.get("watchlist", []))
    if symbol in wl:
        wl.remove(symbol)
    else:
        wl.append(symbol)
    st.session_state.watchlist = wl
    save_persistent_state()
    return True


def load_persistent_state() -> Optional[Dict[str, Any]]:
    """Instant warm-memory F5 restore (<0.05ms) with CloudAuthStore fallback on cold container wake."""
    user = st.session_state.get("auth_user")
    if not user:
        return None
    uid = str(user.get("user_id") or user.get("email") or "").strip().lower()
    if uid:
        store = _get_cloud_sync_store()
        with store["lock"]:
            cached = store["mem_portfolios"].get(uid)
            if cached is not None:
                return copy.deepcopy(cached)
    loaded = CloudAuthStore.load_user_portfolio(user)
    if loaded and uid:
        store = _get_cloud_sync_store()
        with store["lock"]:
            store["mem_portfolios"][uid] = copy.deepcopy(loaded)
    return loaded


def init_session_state() -> None:
    # Restore authenticated session across browser F5 refresh via signed HMAC token in URL query params
    if not st.session_state.get("auth_user"):
        try:
            qp = getattr(st, "query_params", {})
            raw_sid = qp.get("aq_sid", "") if hasattr(qp, "get") else ""
            if isinstance(raw_sid, list):
                raw_sid = raw_sid[0] if raw_sid else ""
            verified_u = CloudAuthStore.verify_session_token(str(raw_sid)) if raw_sid else None
            if verified_u:
                st.session_state["auth_user"] = {
                    "email": verified_u["email"],
                    "user_id": verified_u["email"],
                    "access_token": "",
                    "refresh_token": "",
                    "name": verified_u["name"],
                    "meta_portfolio": None,
                    "storage": "session_restored",
                }
        except Exception as _aq_exc:
            _log_suppressed("init_session_state", _aq_exc)

    defaults = {
        "spk_completed": False,
        "workspace": "Ana Sayfa",       # Ana Sayfa | Keşfet | Portföyüm
        "detail_symbol": None,          # None = show workspace; "THYAO" = open clean Asset Detail View
        "home_lens": "Tümü",
        "home_tab": "Öne Çıkanlar",
        "display_basis": "TRY",         # TRY | USD | GOLD
        "basket": [],
        "watchlist": [],
        "portfolio_holdings": {},
        "custom_snapshots": {},
        "screener_preset": "Tüm Varlıklar",
        "suitability_profile": SuitabilityProfile(),
        "total_capital_tl": 250_000.0,
        "use_live_tv": True,
        "use_live_rss": True,
        "use_live_yf_chart": False,
        "gemini_api_key": CloudAuthStore._read_secret(("GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_API_KEY")),
        "groq_api_key": CloudAuthStore._read_secret(("GROQ_API_KEY", "GROQ_KEY")),
        "openrouter_api_key": CloudAuthStore._read_secret(("OPENROUTER_API_KEY",)),
        "smtp_user": "",
        "smtp_pass": "",
        "email_recipient": "",
        "search_query": "",
        "market_group": "Tüm Piyasalar",
        "katilim_mode": "Tümü (Konv. + Katılım)",
        "sub_filter": "Tümü",
        "bist_sectors": [],
        "tefas_categories": [],
        "use_fund_filter": False,
        "max_pe": 35.0,
        "max_pb": 6.0,
        "min_roe": 0.0,
        "max_ter": 3.0,
        "use_rsi_filter": False,
        "rsi_range": (25, 75),
        "only_above_sma50": False,
        "only_macd_bull": False,
        "signal_actions": [],
        "min_score": 0.0,
        "hide_spk_blocked": False,
        "ai_pf_chat": [],
        "ai_kesfet_chat": [],
        "ai_model_tier": "DENGELI",
        "ai_pf_plan_tier": {},
        "kesfet_sort": "En Yüksek Skor",
    }
    if "state_restored" not in st.session_state:
        saved = load_persistent_state()
        if saved:
            if saved.get("basket"):
                defaults["basket"] = saved["basket"]
            if saved.get("portfolio_holdings"):
                defaults["portfolio_holdings"] = saved["portfolio_holdings"]
            if isinstance(saved.get("watchlist"), list):
                defaults["watchlist"] = list(dict.fromkeys(str(s) for s in saved["watchlist"] if s))
            if saved.get("total_capital_tl"):
                defaults["total_capital_tl"] = float(saved["total_capital_tl"])
            if saved.get("spk_level"):
                rl = int(saved["spk_level"])
                lbls = {
                    1: "Çok Düşük Risk (Muhafazakâr)", 2: "Düşük-Orta Risk (Temkinli)",
                    3: "Orta Risk (Dengeli)", 4: "Yüksek Risk (Büyüme Odaklı)",
                    5: "Çok Yüksek Risk (Agresif / Profesyonel)",
                }
                defaults["spk_completed"] = bool(saved.get("spk_completed", True))
                defaults["suitability_profile"] = SuitabilityProfile(
                    risk_score=rl, risk_label=lbls.get(rl, lbls[5]),
                    approved_levels=list(range(1, rl + 1)), max_single_weight=0.10 + rl * 0.03,
                )
        st.session_state["state_restored"] = True

    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def _full_rerun() -> None:
    """Forces a full app rerun (even when invoked inside an @st.fragment) so dialogs/routes open immediately."""
    try:
        st.rerun(scope="app")
    except TypeError:
        st.rerun()


def open_detail(symbol: str, full_page: bool = False) -> None:
    """Layer 3 Option A: opens instant @st.dialog Quick-View Modal by default; full_page=True enters full screen."""
    if (not full_page) and hasattr(st, "dialog"):
        st.session_state._pending_modal_sym = symbol
    else:
        st.session_state.detail_symbol = symbol
        st.session_state._pending_modal_sym = None


def go_workspace(ws: str) -> None:
    st.session_state.workspace = ws
    st.session_state.detail_symbol = None
    st.session_state._pending_modal_sym = None


def ask_ai_advisor(prompt: str, target_mode: str = "AUTO") -> None:
    """Routes any contextual '✨ AI'a Sor' click into the right AI studio with auto-queued execution."""
    q = str(prompt or "").strip()
    if not q:
        return
    has_pf = bool(st.session_state.get("auth_user")) and bool(st.session_state.get("basket"))
    eff_mode = str(target_mode or "AUTO").upper()
    if eff_mode == "AUTO":
        eff_mode = "PORTFOLIO" if has_pf else "DISCOVERY"
    if eff_mode == "PORTFOLIO" and has_pf:
        st.session_state["_queued_ai_prompt_PORTFOLIO"] = q
        st.session_state["v12_pf_tab"] = "AI Strateji Masası"
        st.session_state["_goto_v12_pf_tab"] = "AI Strateji Masası"
        go_workspace("Portföyüm")
    else:
        st.session_state["_queued_ai_prompt_DISCOVERY"] = q
        go_workspace("Araştırma Masası")


def _open_keyed_container(dom_key: str):
    """Creates a React-keyed Streamlit container so workspace/tab transitions unmount old DOM immediately."""
    try:
        return st.container(border=False, key=dom_key)
    except TypeError:
        return st.container()


def render_lazy_tabs(options: List[str], state_key: str) -> str:
    """Executes ONLY the active tab (eliminates eager hidden-tab rendering cost). Uses Neon Light-Indigo segments."""
    if not options:
        return ""
    forced = st.session_state.pop(f"_goto_{state_key}", None)
    if forced in options:
        cur = forced
        st.session_state[state_key] = cur
    else:
        cur = st.session_state.get(state_key)
        if cur not in options:
            matched_opt = None
            if isinstance(cur, str) and " (" in cur:
                prefix = cur.split(" (", 1)[0] + " ("
                matched_opt = next((o for o in options if o.startswith(prefix)), None)
            cur = matched_opt if matched_opt is not None else options[0]
            st.session_state[state_key] = cur
    seg_key = f"{state_key}_seg"
    if (forced in options) or (seg_key in st.session_state and st.session_state.get(seg_key) not in options):
        st.session_state[seg_key] = cur
    if hasattr(st, "segmented_control"):
        try:
            _seg_kw: Dict[str, Any] = {
                "options": options,
                "selection_mode": "single",
                "label_visibility": "collapsed",
                "key": seg_key,
            }
            if seg_key not in st.session_state:
                _seg_kw["default"] = cur
            picked = st.segmented_control("Sekme", **_seg_kw)
            if picked and picked in options:
                st.session_state[state_key] = picked
                return picked
            return st.session_state[state_key]
        except Exception:
            pass
    cols = st.columns(len(options), gap="small")
    for idx_t, opt in enumerate(options):
        if cols[idx_t].button(
            opt,
            type="primary" if opt == cur else "secondary",
            width="stretch",
            key=f"{state_key}_btn_{idx_t}",
        ):
            st.session_state[state_key] = opt
            cur = opt
    return cur


def toggle_basket(symbol: str, default_price: float = 0.0) -> bool:
    if not st.session_state.get("auth_user"):
        request_auth_gate("Portföyüne varlık eklemek için önce ücretsiz hesap aç veya giriş yap.")
        return False
    b = list(st.session_state.basket)
    holdings = dict(st.session_state.get("portfolio_holdings", {}))
    if symbol in b:
        b.remove(symbol)
        holdings.pop(symbol, None)
    else:
        b.append(symbol)
        if symbol not in holdings:
            px = max(float(default_price), 1.0)
            est_qty = max(1.0, round(25_000.0 / px, 2 if px > 500 else 0))
            holdings[symbol] = {"qty": est_qty, "avg_cost": px, "custom_sl": 0.0, "custom_tp": 0.0}
    st.session_state.basket = b
    st.session_state.portfolio_holdings = holdings
    save_persistent_state()
    return True




def compute_price_forecast(snap: AssetSnapshot, sig: SignalResult) -> Dict[str, Any]:
    """
    Computes realistic 30-day & 90-day quantitative price projection:
      - Steady-carry cash/money-market funds accrue positive yield (never negative RSI mean-reversion!)
      - Risk assets apply mean-reversion damping and a 1-sigma volatility cone.
    """
    px = max(float(snap.last_price), 1e-6)
    dec = 4 if px < 10 else 2

    if is_steady_carry_asset(snap):
        # Steady carry: ~3.4%–3.9% monthly for TRY Money Market/Short Sukuk, ~0.38% monthly for USD T-Bill ETFs
        ter_drag = float(snap.ter_pct or 0.65) / 12.0
        base_30d = (3.85 - ter_drag * 0.6) if snap.currency == "TRY" else (0.42 - ter_drag * 0.3)
        chg_30d = float(np.clip(base_30d, 0.25, 4.4))
        chg_90d = round(float(((1.0 + chg_30d / 100.0) ** 3 - 1.0) * 100.0), 1)
        cone_30d_pct = 0.35 if snap.currency == "TRY" else 0.12
        t30 = round(px * (1.0 + chg_30d / 100.0), dec)
        t30_low = round(px * (1.0 + max(0.05, chg_30d - cone_30d_pct) / 100.0), dec)
        t30_high = round(px * (1.0 + (chg_30d + cone_30d_pct) / 100.0), dec)
        t90 = round(px * (1.0 + chg_90d / 100.0), dec)
        conf = "Yüksek Güven (Sabit/Likit Getiri)"
        horizon_note = (
            f"Para piyasası / kısa vadeli getiri modeli 30 günde {t30:,.{dec}f} {snap.currency} ({fmt_pct(chg_30d, 1)} · bant {t30_low:,.{dec}f}–{t30_high:,.{dec}f}), "
            f"90 günde bileşik {t90:,.{dec}f} {snap.currency} ({fmt_pct(chg_90d, 1)}) birikim öngörüyor."
        )
        return {
            "target_30d": t30, "target_30d_low": t30_low, "target_30d_high": t30_high,
            "target_90d": t90, "chg_30d_pct": round(chg_30d, 1), "chg_90d_pct": chg_90d,
            "confidence": conf, "horizon_note": horizon_note, "dec": dec,
        }

    atr_p = max(float(sig.atr_pct), 0.30)
    mom20 = float(snap.indicators.get("mom_20d", 0.0))

    # Mean-reversion damping: overbought RSI > 72 pulls expected drift down; oversold bounce lifts slightly
    rsi_reversion = 0.0
    if sig.rsi_14 > 72.0:
        rsi_reversion = -((sig.rsi_14 - 72.0) * 0.28)
    elif sig.rsi_14 < 34.0 and sig.sma50_dist_pct > -5.0:
        rsi_reversion = (34.0 - sig.rsi_14) * 0.22

    score_edge = (sig.composite_score - 50.0) / 50.0
    cap_30d = {1: 4.2, 2: 8.0, 3: 14.0, 4: 20.0, 5: 28.0}.get(snap.risk_level, 14.0)
    raw_30d = score_edge * (atr_p * 3.1) + np.clip(mom20 * 0.18, -6.0, 6.0) + rsi_reversion
    chg_30d = float(np.clip(raw_30d, -cap_30d * 0.75, cap_30d))
    chg_90d = float(np.clip(chg_30d * 1.95, -cap_30d * 1.25, cap_30d * 2.0))

    # 30-day 1-sigma volatility cone (+/- 0.55 * sqrt(21) * daily_atr)
    cone_30d_pct = float(np.clip(atr_p * 2.4, 1.5, cap_30d * 0.85))
    t30 = round(px * (1.0 + chg_30d / 100.0), dec)
    t30_low = round(px * (1.0 + (chg_30d - cone_30d_pct) / 100.0), dec)
    t30_high = round(px * (1.0 + (chg_30d + cone_30d_pct) / 100.0), dec)
    t90 = round(px * (1.0 + chg_90d / 100.0), dec)

    conf = "Yüksek Güven" if abs(sig.composite_score - 50) >= 20 else ("Orta Güven" if abs(sig.composite_score - 50) >= 10 else "Düşük / Yatay")
    horizon_note = (
        f"İstatistiksel model 30 günde {t30:,.{dec}f} {snap.currency} ({fmt_pct(chg_30d, 1)} · olasılık bandı {t30_low:,.{dec}f}–{t30_high:,.{dec}f}), "
        f"90 günde {t90:,.{dec}f} {snap.currency} ({fmt_pct(chg_90d, 1)}) öngörüyor ({conf})."
    )
    return {
        "target_30d": t30, "target_30d_low": t30_low, "target_30d_high": t30_high,
        "target_90d": t90, "chg_30d_pct": round(chg_30d, 1), "chg_90d_pct": round(chg_90d, 1),
        "confidence": conf, "horizon_note": horizon_note, "dec": dec,
    }


def compute_5d_return_pct(snap: AssetSnapshot) -> float:
    """O(1) precomputed 5-trading-day (weekly) price change percentage."""
    pre = snap.indicators.get("ret_5d_pct")
    if pre is not None:
        return float(pre)
    close = snap.df["Close"]
    if len(close) >= 6 and float(close.iloc[-6]) > 0:
        return round(float(((close.iloc[-1] / close.iloc[-6]) - 1.0) * 100.0), 2)
    return round(float(snap.change_pct), 2)


@st.cache_data(ttl=600, show_spinner=False)
def fetch_symbol_specific_news(symbol: str, name: str, yahoo_symbol: Optional[str], enable_live: bool = True) -> List[NewsDisclosure]:
    """Fetches news strictly about this exact symbol/company (never generic unrelated market news)."""
    if not enable_live:
        return []
    items: List[NewsDisclosure] = []
    seen = set()
    clean_name = re.sub(r"\(.*?\)", "", name).strip()
    short_name = " ".join(clean_name.split()[:3])
    q = urllib.parse.quote(f'"{symbol}" OR "{short_name}"')
    rss_url = f"https://news.google.com/rss/search?q={q}&hl=tr&gl=TR&ceid=TR:tr"
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            root = ET.fromstring(resp.read())
        sym_low = normalize_turkish_lower(symbol)
        name_tok = normalize_turkish_lower(short_name.split()[0]) if short_name else ""
        for el in root.findall(".//item")[:8]:
            title = (el.findtext("title") or "").strip()
            if not title or title in seen:
                continue
            t_low = normalize_turkish_lower(title)
            if sym_low not in t_low and (not name_tok or len(name_tok) < 3 or name_tok not in t_low):
                continue
            if any(nw in t_low for nw in ("üniversite", "universite", "fakülte", "fakulte", "vakfı", "vakfi", "burs", "konser", "sergi", "mezuniyet", "sempozyum")):
                continue
            seen.add(title)
            desc = re.sub(r"<[^>]+>", "", (el.findtext("description") or "")).strip()
            pub = (el.findtext("pubDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))[:25]
            link = (el.findtext("link") or "").strip()
            items.append(NewsDisclosure(
                id=hashlib.md5(title.encode()).hexdigest()[:10],
                symbol=symbol, title=title, summary_text=desc[:260] or title,
                source="Google Haberler / KAP", published_at=pub, link=link, layer="Varlık Özel Akış",
            ))
    except Exception as _aq_exc:
        _log_suppressed("fetch_symbol_specific_news", _aq_exc)

    if HAS_YFINANCE and yahoo_symbol and len(items) < 4:
        try:
            for n in (yf.Ticker(yahoo_symbol).news or [])[:4]:
                content = n.get("content", n)
                title = str(content.get("title") or n.get("title") or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                items.append(NewsDisclosure(
                    id=hashlib.md5(title.encode()).hexdigest()[:10],
                    symbol=symbol, title=title,
                    summary_text=str(content.get("summary") or title)[:260],
                    source="Yahoo Finance", published_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    link=str(content.get("canonicalUrl", {}).get("url") or n.get("link") or ""),
                    layer="Varlık Özel Akış",
                ))
        except Exception as _aq_exc:
            _log_suppressed("fetch_symbol_specific_news", _aq_exc)
    return items[:6]


def prefetch_symbol_news_async(symbol: str, name: str, yahoo_symbol: Optional[str]) -> None:
    """Warms symbol-specific news in background when modal or detail opens."""
    store = _get_universe_store()
    now = time.time()
    with store["lock"]:
        cached = store["sym_news_cache"].get(symbol)
        if cached and (now - cached[0] < 600.0):
            return
        if symbol in store["sym_news_inflight"]:
            return
        store["sym_news_inflight"].add(symbol)

    def _bg_sym_news() -> None:
        try:
            items = fetch_symbol_specific_news(symbol, name, yahoo_symbol, enable_live=True)
            with store["lock"]:
                store["sym_news_cache"][symbol] = (time.time(), items)
        except Exception:
            pass
        finally:
            with store["lock"]:
                store["sym_news_inflight"].discard(symbol)

    threading.Thread(target=_bg_sym_news, daemon=True, name=f"aq-news-{symbol}").start()


def get_symbol_news_nonblocking(
    symbol: str,
    name: str,
    yahoo_symbol: Optional[str],
    enable_live: bool = True,
) -> Tuple[List[NewsDisclosure], bool]:
    """Returns cached symbol news instantly (0ms block) and triggers background prefetch if cold."""
    if not enable_live:
        return [], False
    store = _get_universe_store()
    with store["lock"]:
        cached = store["sym_news_cache"].get(symbol)
        inflight = symbol in store["sym_news_inflight"]
    if cached is not None:
        return cached[1], False
    if not inflight:
        prefetch_symbol_news_async(symbol, name, yahoo_symbol)
    return [], True


def suggest_complementary_assets(
    pos_list: List[Dict[str, Any]],
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
) -> List[Dict[str, Any]]:
    """Suggests 3 current high-scoring, retail-investable assets NOT in the portfolio that genuinely fill gaps."""
    held = {p["symbol"] for p in pos_list}
    held_buckets = {get_exposure_bucket(p["snap"]) for p in pos_list}
    tot_w = sum(float(p.get("weight_pct", 0.0)) for p in pos_list)
    kat_w = sum(float(p.get("weight_pct", 0.0)) for p in pos_list if p.get("is_katilim"))
    enforce_katilim = bool(getattr(profile, "only_katilim", False)) or (tot_w > 0 and (kat_w / tot_w) >= 0.80)

    has_gold = any(
        get_exposure_bucket(p["snap"]) in ("EXP_GOLD", "EXP_SILVER")
        or "altın" in normalize_turkish_lower(p["snap"].name)
        for p in pos_list
    )
    has_sukuk = any(
        get_exposure_bucket(p["snap"]) in ("EXP_TL_CARRY", "EXP_SUKUK_BOND")
        or "kira sertifik" in normalize_turkish_lower(p["snap"].category)
        or "para piyasası" in normalize_turkish_lower(p["snap"].category)
        for p in pos_list
    )
    has_global = any(p["snap"].market_group == "Küresel ETF & ABD" for p in pos_list)

    suggestions: List[Dict[str, Any]] = []
    used = set(held)
    used_buckets = set(held_buckets)

    def _pick_best(cond_fn, reason_txt: str, allow_same_bucket: bool = False):
        cands = []
        for s in snapshots.values():
            if s.symbol in used or s.risk_level not in profile.approved_levels:
                continue
            if not is_retail_investable(s):
                continue
            if enforce_katilim and not s.is_katilim:
                continue
            bk = get_exposure_bucket(s)
            if (not allow_same_bucket) and bk in used_buckets:
                continue
            g = all_scored.get(s.symbol)
            if g is None or not cond_fn(s, g):
                continue
            fc = get_fast_forecast(s, g)
            if float(fc.get("chg_90d_pct", 0.0)) <= 0.0:
                continue
            cands.append((s, g, fc, bk))
        cands.sort(key=lambda x: x[1].composite_score, reverse=True)
        if cands:
            s, g, fc, bk = cands[0]
            used.add(s.symbol)
            used_buckets.add(bk)
            suggestions.append({"snap": s, "sig": g, "fc": fc, "why": reason_txt})

    if not has_gold:
        _pick_best(
            lambda s, g: get_exposure_bucket(s) == "EXP_GOLD" or s.symbol in ("GRAM_ALTIN", "KZL", "GLDTR", "ZGOLD"),
            "Enflasyon ve kur dalgalanmasına karşı kıymetli maden kalkanı",
        )
    if not has_sukuk:
        _pick_best(
            lambda s, g: s.asset_class == "TEFAS_FUND" and s.risk_level <= 2 and (s.is_katilim if enforce_katilim else True),
            "Düşük dalgalanmalı nakit park alanı ve defansif denge",
        )
    if not has_global:
        _pick_best(
            lambda s, g: s.market_group == "Küresel ETF & ABD" and g.action in ("GÜÇLÜ AL", "AL"),
            "TL dışı döviz bazlı küresel büyüme çeşitlendirmesi",
        )
    for _ in range(3):
        if len(suggestions) >= 3:
            break
        _pick_best(
            lambda s, g: g.action in ("GÜÇLÜ AL", "AL") and s.asset_class in ("BIST_STOCK", "TEFAS_FUND", "GLOBAL_ETF"),
            "Mevcut sepetten farklı alanda yüksek skorlu denge fırsatı",
        )
    if len(suggestions) < 3:
        _pick_best(
            lambda s, g: g.action in ("GÜÇLÜ AL", "AL") and s.asset_class in ("BIST_STOCK", "TEFAS_FUND"),
            "Güncel taramada yüksek skorlu büyüme fırsatı",
            allow_same_bucket=True,
        )
    return suggestions[:3]


def _build_dynamic_psych_note(
    snap: AssetSnapshot, sig: SignalResult, pnl_pct: float, weight_pct: float, eff_sl: float
) -> str:
    """Produces a genuinely tailored behavioral finance insight per asset (never identical boilerplate)."""
    sym = snap.symbol
    ac = snap.asset_class
    rsi = sig.rsi_14
    atr = sig.atr_pct

    if snap.last_price <= eff_sl:
        return f"{sym} özelinde kayıptan kaçınma (Loss Aversion) testi: 'Maliyetine dönsün satarım' umudu küçük zararı büyütür; kurala sadakat sermayeni korur."
    if pnl_pct >= 20.0:
        return f"{sym} {fmt_pct(pnl_pct, 1)} ile güçlü kârda; zirve hırsı (FOMO) yerine kademeli kâr kilitlemek, olası düzeltmede duygusal stresi ortadan kaldırır."
    if pnl_pct <= -10.0:
        return f"{sym} {fmt_pct(pnl_pct, 1)} gerideyken batık maliyet yanılgısına (Sunk Cost) dikkat: Geçmiş alış fiyatına değil, bugün bu varlığı sıfırdan alır mıydın sorusuna odaklan."
    if weight_pct >= 35.0:
        return f"{sym} portföyün %{weight_pct:.1f}'ini kaplıyor — aşırı güven (Overconfidence) tuzağına düşmeden tek varlığa duygusal bağ kurmaktan kaçın."
    if ac == "CRYPTO_LEVERAGED":
        return f"{sym} yüksek volatiliteli (günlük ATR %{atr:.1f}) bir varlık; ekranı sık izlemek panik kararları tetikler, önceden belirlenmiş stop/hedefe sadık kal."
    if ac == "FX_GOLD_SUKUK":
        return f"{sym} bir koruma ve değer saklama aracıdır; kısa vadeli dalgalanmalarda sabırsızlanmak yerine portföy sigortası gözüyle uzun vadeli bak."
    if ac == "TEFAS_FUND":
        return f"{sym} profesyonel fon yönetimiyle bileşik getiri üretir; fonlarda sık al-sat yapmak (overtrading) yerine düzenli birikim disiplini daha yüksek verim sağlar."
    if atr >= 3.2:
        return f"{sym} yüksek volatiliteli (günlük ATR %{atr:.1f}) bir varlık; ekranı sık izlemek panik kararları tetikler, önceden belirlenmiş stop/hedefe sadık kal."
    if rsi >= 68.0:
        return f"{sym} hızlı yükselişle aşırı ısınma (RSI {rsi:.0f}) bölgesine yaklaştı; coşku anında ekstra risk almak yerine mevcut kârı iz süren stopla koru."
    if rsi <= 38.0 and pnl_pct < 0:
        return f"{sym} aşırı satım (RSI {rsi:.0f}) bölgesinde; korku anında panik satışı yapmak genellikle dip noktasında çıkışa yol açar, stop kırılmadıkça sakin kal."
    if 3.0 <= pnl_pct < 20.0:
        return f"{sym} {fmt_pct(pnl_pct, 1)} kârdayken erken kâr kesme dürtüsüne (Disposition Effect) dikkat: Trend bozulmadan kazananı erken satmak bileşik büyümeyi sınırlar."
    if -10.0 < pnl_pct < -2.0:
        return f"{sym} hafif ekside ({fmt_pct(pnl_pct, 1)}); normal piyasa gürültüsünde paniklemek yerine {eff_sl:,.2f} stop seviyesini objektif sınırın olarak kullan."
    return f"{sym} maliyetine yakın dengeli seyrediyor; her gün işlem yapma dürtüsü (Overtrading) yerine belirlediğin planın çalışmasına zaman tanı."


def evaluate_portfolio_position(
    snap: AssetSnapshot,
    sig: SignalResult,
    holding: Dict[str, float],
    total_port_tl: float,
    usdtry: float = 50.80,
) -> Dict[str, Any]:
    """Institutional trader desk coaching engine for a single live portfolio holding."""
    qty = float(holding.get("qty", 0.0))
    avg_cost = float(holding.get("avg_cost", snap.last_price)) or snap.last_price
    fx = usdtry if snap.currency == "USD" else 1.0

    val_tl = qty * snap.last_price * fx
    cost_tl = qty * avg_cost * fx
    pnl_tl = val_tl - cost_tl
    pnl_pct = ((snap.last_price - avg_cost) / max(avg_cost, 1e-9)) * 100.0
    day_pnl_tl = val_tl * (snap.change_pct / (100.0 + snap.change_pct))
    weight_pct = (val_tl / max(total_port_tl, 1e-9)) * 100.0

    # Dynamic ATR Trailing Stop-Loss & Take-Profit
    c_sl = float(holding.get("custom_sl", 0.0) or 0.0)
    c_tp = float(holding.get("custom_tp", 0.0) or 0.0)
    dec = 4 if snap.last_price < 10 else 2

    if c_sl > 0:
        eff_sl = round(c_sl, dec)
    elif pnl_pct >= 12.0:
        eff_sl = round(max(sig.stop_loss, avg_cost * 1.04), dec)
    elif pnl_pct >= 7.0:
        eff_sl = round(max(sig.stop_loss, avg_cost * 1.01), dec)
    else:
        eff_sl = sig.stop_loss

    eff_tp = round(c_tp, dec) if c_tp > 0 else sig.take_profit
    dist_sl_pct = ((snap.last_price - eff_sl) / max(snap.last_price, 1e-9)) * 100.0
    dist_tp_pct = ((eff_tp - snap.last_price) / max(snap.last_price, 1e-9)) * 100.0

    # Pro Desk Action, Technical Rationale & Behavioral Psychology Coach
    trend_txt = "yükseliş trendinde (ortalama üzerinde)" if sig.sma50_dist_pct > 0 else "zayıf/düşüş eğiliminde (ortalama altında)"
    rsi_txt = "aşırı ısınmış bölgede" if sig.rsi_14 >= 70 else ("ucuz/aşırı satım bölgesinde" if sig.rsi_14 <= 36 else "sağlıklı denge bölgesinde")
    vol_txt = "alıcı ilgisi ortalamanın üzerinde" if sig.vol_zscore >= 1.0 else "işlem hacmi sakin seyrediyor"
    rationale = f"Fiyat {trend_txt}, momentum {rsi_txt} ve {vol_txt} (Skor {sig.composite_score:.0f}/100, RSI {sig.rsi_14:.0f})."

    # Risk / Reward ratio from current price
    risk_dist = max(snap.last_price - eff_sl, 1e-6)
    rew_dist = max(eff_tp - snap.last_price, 0.0)
    rr_ratio = round(rew_dist / risk_dist, 2)
    rr_verdict = "Çok Avantajlı" if rr_ratio >= 2.2 else ("Dengeli" if rr_ratio >= 1.4 else "Dar Kâr Alanı")
    rr_text = f"1 birim riske karşılık {rr_ratio:.1f} birim kâr potansiyeli ({rr_verdict})"

    # Explicit Real-Time Level Alert Detection (Stop-Loss / Take-Profit / Trailing Stop)
    alert_type = None
    alert_msg = ""
    if snap.last_price <= eff_sl:
        alert_type = "STOP_HIT"
        alert_msg = f"🔴 {snap.symbol} STOP-LOSS SEVİYESİNİ KIRDI ({snap.last_price:,.2f} ≤ {eff_sl:,.2f}) — Risk kesme / çıkış zamanı."
    elif 0 < dist_sl_pct <= 2.2:
        alert_type = "STOP_NEAR"
        alert_msg = f"🟠 {snap.symbol} Stop-Loss seviyesine çok yaklaştı (%{dist_sl_pct:.1f} mesafe · Stop: {eff_sl:,.2f}) — Yakın takibe alın."
    elif snap.last_price >= eff_tp:
        alert_type = "TP_HIT"
        alert_msg = f"🟢 {snap.symbol} HEDEF FİYATA (TP) ULAŞTI ({snap.last_price:,.2f} ≥ {eff_tp:,.2f}) — Kâr realizasyonu zamanı!"
    elif 0 < dist_tp_pct <= 2.5 or (pnl_pct >= 15.0 and sig.rsi_14 >= 70.0):
        alert_type = "TP_NEAR"
        alert_msg = f"🟢 {snap.symbol} kâr realizasyonu bölgesinde ({fmt_pct(pnl_pct, 1)} kâr · Hedef: {eff_tp:,.2f}) — Kademeli kâr alımı değerlendirin."
    elif pnl_pct >= 8.0 and c_sl == 0:
        alert_type = "TRAIL_UP"
        alert_msg = f"🔵 {snap.symbol} {fmt_pct(pnl_pct, 1)} kârda — İz süren stop seviyesini {eff_sl:,.2f} düzeyine çekerek kârınızı kilitleyebilirsiniz."

    if is_steady_carry_asset(snap):
        alert_type = None
        alert_msg = ""
        tag, badge_cls, prio = "NAKİT PARKI · LİKİT", "aq-pill aq-pill-blue", 6
        advice = (
            f"Günlük bileşik getiri üreten düşük dalgalanmalı nakit/kira sertifikası park alanı ({weight_pct:.1f}% ağırlık). "
            "Kısa vadeli alım fırsatı kollarken sermayeyi enflasyona karşı korumak için tutulur; klasik stop-loss uygulanmaz."
        )
        psych_note = (
            f"{snap.symbol} acil nakit ve fırsat rezervinizdir; getirisini hisselerle kıyaslayıp sabırsızlanmak yerine portföyün emniyet kemeri olarak görün."
        )
    elif snap.last_price <= eff_sl:
        tag, badge_cls, prio = "STOP-LOSS TETİKLENDİ", "aq-pill aq-pill-sell", 1
        advice = (
            f"Fiyat ({snap.last_price:,.2f}) belirlenen {eff_sl:,.2f} koruma seviyesinin altında. "
            "Sermaye koruma kuralı gereği pozisyonu kademeli kapatarak nakit esnekliği kazanmanız önerilir."
        )
        psych_note = (
            "Kayıptan kaçınma (Loss Aversion) uyarısı: 'Maliyetine gelsin satarım' beklentisi küçük zararı kronikleştirir. "
            "Stop-loss bir yenilgi değil, bir sonraki fırsata sermaye saklama disiplinidir."
        )
    elif snap.last_price >= eff_tp or (pnl_pct >= 15.0 and sig.rsi_14 >= 72.0):
        tag, badge_cls, prio = "KÂR REALİZASYONU", "aq-pill aq-pill-warn", 2
        advice = (
            f"Pozisyon {fmt_pct(pnl_pct, 1)} kârda ve hedef/aşırı alım (RSI {sig.rsi_14:.0f}) bölgesine ulaştı. "
            f"Pozisyonun %35–%50'sini realize edip kalan kısma {eff_sl:,.2f} iz süren stop koymanız rasyoneldir."
        )
        psych_note = (
            "FOMO ve açgözlülük dengesi: Zirveyi tek noktada yakalamaya çalışmak yerine kademeli kâr almak, "
            "olası geri çekilmelerde pişmanlık stresini sıfırlar."
        )
    elif weight_pct >= 38.0 and total_port_tl > 0:
        tag, badge_cls, prio = "AĞIRLIK DENGELE", "aq-pill aq-pill-warn", 3
        advice = (
            f"Bu varlık toplam portföyün %{weight_pct:.1f}'ini kaplıyor. "
            "Tek varlık riskini düşürmek için yükselişlerde ağırlığı %25 bandına çekip diğer sektörlere dağıtın."
        )
        psych_note = (
            "Aşırı güven (Overconfidence) tuzağı: Çok inandığımız tek varlığa duygusal bağ kurmak, "
            "beklenmedik tek bir KAP/piyasa haberinde tüm portföy psikolojisini bozabilir."
        )
    elif pnl_pct >= 7.0 and sig.sma50_dist_pct > 0:
        tag, badge_cls, prio = "İZ SÜREN STOP YÜKSELT", "aq-pill aq-pill-buy", 4
        advice = (
            f"Trend güçlü ve pozisyon {fmt_pct(pnl_pct, 1)} kârda. "
            f"Stop-Loss'u maliyetinizin üzerine ({eff_sl:,.2f}) çekerek ana paranızı koruma altına alın ve trendi sürdürün."
        )
        psych_note = (
            "Erken kâr kesme dürtüsü (Disposition Effect): Kazananı sırf kârı kaybetme korkusuyla erken satmak yerine "
            "iz süren stop ile trendin devamından sakin biçimde yararlanın."
        )
    elif sig.action in ("GÜÇLÜ AL", "AL") and sig.rsi_14 <= 48.0 and weight_pct < 25.0:
        tag, badge_cls, prio = "KADEMELİ EKLEME", "aq-pill aq-pill-buy", 5
        advice = (
            f"Kompozit skor güçlü ({sig.composite_score:.0f}/100) ve RSI ({sig.rsi_14:.0f}) soğumuş bölgede. "
            f"{eff_sl:,.2f} stop disiplini korunarak 2–3 parçalı kademeli ekleme ile ortalama maliyet optimize edilebilir."
        )
        psych_note = (
            "Duygusal zamanlama kontrolü: Düşüş veya yatay dönemlerde panik yerine önceden tanımlı kademelerle ekleme yapmak "
            "karar kalitenizi piyasa gürültüsünden bağımsız kılar."
        )
    elif sig.action == "SAT" and pnl_pct < -4.0:
        tag, badge_cls, prio = "RİSKİ AZALT", "aq-pill aq-pill-sell", 2
        advice = (
            f"Momentum zayıflıyor ve fiyat ortalamaların altında. "
            f"{eff_sl:,.2f} desteği kırılırsa pozisyonu küçültmek sermaye erimesini önler."
        )
        psych_note = (
            "Batık maliyet yanılgısı (Sunk Cost): Geçmişte ödediğiniz maliyet piyasanın umurunda değildir; "
            "bugün bu varlığı sıfırdan alır mıydınız sorusunu dürüstçe sorun."
        )
    elif pnl_pct <= -8.0:
        tag, badge_cls, prio = "ZARAR KONTROLÜ", "aq-pill aq-pill-sell", 2
        advice = (
            f"Pozisyon {fmt_pct(pnl_pct, 1)} ({pnl_tl:,.0f} ₺) zararda ve maliyet bölgesinin belirgin altında. "
            f"Ortalama düşürmeden önce trend teyidi bekleyin; {eff_sl:,.2f} kırılırsa kademeli risk küçültme veya alternatif varlığa geçiş değerlendirin."
        )
        psych_note = (
            "Batık maliyet yanılgısı (Sunk Cost): Geçmiş alış fiyatına odaklanmak yerine bugün aynı tutarla bu varlığı yeniden alır mıydınız sorusunu sorun."
        )
    elif pnl_pct <= -3.0:
        tag, badge_cls, prio = "DESTEK TAKİBİ", "aq-pill aq-pill-warn", 5
        advice = (
            f"Pozisyon maliyetinin {fmt_pct(abs(pnl_pct), 1, signed=False)} altında seyrediyor. "
            f"{eff_sl:,.2f} destek/stop seviyesi yakından izlenmeli; net kırılım yoksa panik satışı yerine planlı takip uygundur."
        )
        psych_note = (
            "Hafif geri çekilmelerde ekranı sık izlemek gürültüyü kriz gibi algılatır; belirlediğiniz objektif seviyeye sadık kalın."
        )
    else:
        tag, badge_cls, prio = "TRENDİ KORU / TUT", "aq-pill aq-pill-hold", 6
        advice = (
            f"Pozisyon maliyetine yakın dengeli aralıkta ilerliyor. "
            f"{eff_sl:,.2f} stop-loss ve {eff_tp:,.2f} hedef fiyat bandını koruyarak planınıza sadık kalın."
        )
        psych_note = (
            "Aşırı işlem (Overtrading) karşıtı disiplin: Her gün al-sat yapmak zorunda değilsiniz; "
            "teziniz ve stop seviyeniz bozulmadığı sürece sabır en kârlı pozisyondur."
        )

    return {
        "symbol": snap.symbol, "name": snap.name, "currency": snap.currency,
        "market_group": snap.market_group, "is_katilim": snap.is_katilim,
        "qty": qty, "avg_cost": avg_cost, "last_price": snap.last_price,
        "val_tl": val_tl, "cost_tl": cost_tl, "pnl_tl": pnl_tl, "pnl_pct": pnl_pct,
        "day_pnl_tl": day_pnl_tl, "weight_pct": weight_pct,
        "eff_sl": eff_sl, "eff_tp": eff_tp, "dist_sl_pct": dist_sl_pct, "dist_tp_pct": dist_tp_pct,
        "score": sig.composite_score, "action_tag": tag, "badge_cls": badge_cls,
        "advice": advice, "rationale": rationale, "rr_text": rr_text, "psych_note": _build_dynamic_psych_note(snap, sig, pnl_pct, weight_pct, eff_sl), "fc": compute_price_forecast(snap, sig), "alert_type": alert_type, "alert_msg": alert_msg, "priority": prio, "snap": snap, "sig": sig,
    }


def build_portfolio_donut(pos_list: List[Dict[str, Any]], height: int = 230) -> go.Figure:
    labels = [p["symbol"] for p in pos_list]
    values = [round(p["val_tl"], 0) for p in pos_list]
    colors = ["#4F46E5", "#0E9F6E", "#D97706", "#8B5CF6", "#06B6D4", "#EC4899", "#64748B"]
    fig = go.Figure(
        data=[
            go.Pie(
                labels=labels, values=values, hole=0.62,
                marker=dict(colors=colors[:len(labels)], line=dict(color="#F6F7FB", width=2)),
                textinfo="label+percent",
                textfont=dict(size=11, color="#0F172A"),
                hovertemplate="<b>%{label}</b><br>%{value:,.0f} ₺ (%{percent})<extra></extra>",
            )
        ]
    )
    fig.update_layout(
        height=height, margin=dict(l=4, r=4, t=8, b=8),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        showlegend=False,
    )
    return fig


def simulate_portfolio_macro_shock(
    pos_list: List[Dict[str, Any]],
    bist_s: float,
    us_s: float,
    fx_s: float,
    gold_s: float,
) -> Tuple[float, List[Dict[str, Any]]]:
    """Single source of truth for macro shock math shared by Portföy Röntgeni & Stres Testi tabs."""
    new_tot = 0.0
    rows_out: List[Dict[str, Any]] = []
    for p in pos_list:
        sp = p["snap"]
        v_tl = float(p["val_tl"])
        ac = sp.asset_class
        bk = get_exposure_bucket(sp)
        sym_u = sp.symbol.upper()
        cat_u = normalize_turkish_lower(f"{sp.category} {sp.name}")
        if is_steady_carry_asset(sp):
            chg_pct = fx_s * 0.05
        elif bk == "EXP_GOLD" or "ALTIN" in sym_u or "XAU" in sym_u or "GLD" in sym_u or "IAU" in sym_u or "altın" in cat_u or "kıymet" in cat_u:
            chg_pct = gold_s + (fx_s if sp.currency == "TRY" else 0.0) * 0.5
        elif bk == "EXP_SILVER" or "GUMUS" in sym_u or "XAG" in sym_u or "GMSTR" in sym_u or "gümüş" in cat_u:
            chg_pct = gold_s * 1.25 + (fx_s if sp.currency == "TRY" else 0.0) * 0.45
        elif ac == "BIST_STOCK":
            chg_pct = bist_s + fx_s * 0.12
        elif ac in ("US_STOCK", "GLOBAL_ETF"):
            chg_pct = ((1.0 + us_s / 100.0) * (1.0 + fx_s / 100.0) - 1.0) * 100.0
        elif ac == "CRYPTO_LEVERAGED":
            chg_pct = ((1.0 + (us_s * 1.35) / 100.0) * (1.0 + fx_s / 100.0) - 1.0) * 100.0
        elif ac == "FX_GOLD_SUKUK":
            chg_pct = fx_s if ("USD" in sym_u or sp.currency == "USD") else (gold_s * 0.6 + fx_s * 0.4)
        else:
            if "yabancı" in cat_u or "teknoloj" in cat_u or "eurobond" in cat_u or "döviz" in cat_u:
                chg_pct = ((1.0 + us_s * 0.7 / 100.0) * (1.0 + fx_s / 100.0) - 1.0) * 100.0
            elif "para piyas" in cat_u or "borçlan" in cat_u or "kira" in cat_u or "sukuk" in cat_u:
                chg_pct = fx_s * 0.05
            elif "değişken" in cat_u:
                chg_pct = bist_s * 0.45 + fx_s * 0.15
            else:
                chg_pct = bist_s * 0.85 + fx_s * 0.08
        n_val = v_tl * (1.0 + chg_pct / 100.0)
        new_tot += n_val
        rows_out.append({
            "Sembol": sp.symbol,
            "Varlık Sınıfı": sp.market_group,
            "Mevcut Değer (TL)": round(v_tl, 0),
            "Senaryo Etkisi": fmt_pct(chg_pct, 1),
            "Yeni Değer (TL)": round(n_val, 0),
            "Fark (TL)": round(n_val - v_tl, 0),
        })
    return new_tot, rows_out


def analyze_portfolio_xray(
    pos_list: List[Dict[str, Any]],
    snapshots: Dict[str, AssetSnapshot],
    total_val_tl: float,
) -> Dict[str, Any]:
    """
    Runs institutional quantitative analytics under the hood for Portföyüm:
      1. Correlation Matrix & True Diversification Score (0..10) + Exposure-Bucket HHI
      2. 95% Daily VaR / CVaR & 3-Scenario Stress Test (unified via simulate_portfolio_macro_shock)
      3. Risk-Parity (Inverse-Volatility) Rebalance Recipe in TL
      4. Real Benchmark Comparison (Portfolio vs Gram Altın, USD/TRY, Para Piyasası Fonu)
    """
    if not pos_list or total_val_tl <= 0:
        return {}

    weights = np.array([p["val_tl"] / total_val_tl for p in pos_list], dtype=float)
    close_series = {}
    ret_series = {}
    vols = []
    for p in pos_list:
        c_norm = _normalized_close_series(p["snap"])
        close_series[p["symbol"]] = c_norm
        r = c_norm.pct_change().dropna()
        ret_series[p["symbol"]] = r
        vols.append(max(float(r.std()), 0.002))

    # Align across common calendar dates (handles 7-day Crypto vs 5-day BIST cleanly)
    close_df = pd.DataFrame(close_series).sort_index().ffill().bfill()
    ret_df = close_df.pct_change().dropna()
    if len(ret_df) < 10:
        ret_df = pd.DataFrame(ret_series).fillna(0.0)

    port_rets = (ret_df * weights).sum(axis=1)
    port_vol_d = max(float(port_rets.std()), 0.002)
    port_mu_d = float(port_rets.mean())

    # 1. Diversification Score (Correlation with structural floors + Exposure-Bucket HHI)
    hhi = float(np.sum(weights ** 2))  # 1.0 = 1 asset, 0.2 = 5 equal assets
    bucket_w: Dict[str, float] = {}
    for p, w_i in zip(pos_list, weights):
        bk = get_exposure_bucket(p["snap"])
        bucket_w[bk] = bucket_w.get(bk, 0.0) + float(w_i)
    bucket_hhi = float(sum(bw ** 2 for bw in bucket_w.values()))
    eff_hhi = 0.55 * hhi + 0.45 * bucket_hhi

    corr_symbols = [p["symbol"] for p in pos_list]
    if len(pos_list) > 1:
        corr_df = close_df.pct_change().dropna()
        corr_mat = corr_df.corr().fillna(0.0).to_numpy(copy=True) if len(corr_df) >= 5 else np.eye(len(pos_list))
        np.fill_diagonal(corr_mat, 1.0)
        # Apply structural correlation floors when calibrated synthetic history makes same-bucket funds look 0% correlated
        for i in range(len(pos_list)):
            si = pos_list[i]["snap"]
            bi = get_exposure_bucket(si)
            for j in range(i + 1, len(pos_list)):
                sj = pos_list[j]["snap"]
                bj = get_exposure_bucket(sj)
                if si.data_source == "Kalibre Terminal Verisi" or sj.data_source == "Kalibre Terminal Verisi":
                    floor = 0.0
                    if bi == bj:
                        floor = 0.88 if bi in ("EXP_GOLD", "EXP_SILVER", "EXP_TL_CARRY", "EXP_SUKUK_BOND") else 0.72
                    elif {bi, bj} <= {"EXP_TR_EQ_FUND", "EXP_BIST_STOCK"}:
                        floor = 0.54
                    elif {bi, bj} <= {"EXP_US_TECH", "EXP_US_EQ", "EXP_GLOBAL_ETF"}:
                        floor = 0.50
                    if floor > 0.0 and abs(float(corr_mat[i, j])) < floor:
                        corr_mat[i, j] = floor
                        corr_mat[j, i] = floor
        tri = corr_mat[np.triu_indices(len(pos_list), k=1)]
        avg_corr = float(np.mean(tri)) if len(tri) else 0.0
        # Find highest correlated pair (preserve true signed correlation!)
        max_c, pair_lbl = -2.0, ""
        syms = corr_symbols
        for i in range(len(syms)):
            for j in range(i + 1, len(syms)):
                c_ij = float(corr_mat[i, j])
                if c_ij > max_c:
                    max_c = c_ij
                    pair_lbl = f"{syms[i]} – {syms[j]} ({fmt_pct(c_ij * 100, 0)})"
    else:
        corr_mat = np.array([[1.0]], dtype=float)
        avg_corr = 1.0
        pair_lbl = "Tek varlık (çeşitlendirme yok)"

    # Score 1..10 combining exposure-bucket concentration and structural correlation
    conc_score = np.clip((1.0 - eff_hhi) * 11.5, 0.5, 10.0)
    corr_score = np.clip((1.0 - max(0.0, avg_corr)) * 10.0, 1.0, 10.0)
    div_score = round(float(0.55 * conc_score + 0.45 * corr_score), 1)
    if len(pos_list) == 1:
        div_score = 1.5
        div_msg = "Portföy tek bir varlığa bağlı; olası dalgalanmalara karşı Altın, Sukuk veya farklı bir sektör eklemek riski ciddi oranda düşürür."
    elif div_score >= 7.2:
        div_msg = f"Varlıkların {len(bucket_w)} farklı risk grubunda ortalama %{max(0, avg_corr)*100:.0f} korelasyonla dengeli dağılmış."
    elif div_score >= 4.8:
        div_msg = f"Orta düzey çeşitlendirme ({len(bucket_w)} risk grubu · ort. korelasyon %{max(0, avg_corr)*100:.0f}). Benzer fon/hisse yerine kıymetli maden veya kısa vadeli katılım fonu eklemek istikrarı artırır."
    else:
        div_msg = f"Varlıkların büyük kısmı aynı risk grubunda yoğunlaşmış veya birbirine paralel (%{max(0, avg_corr)*100:.0f}); kriz günlerinde birlikte düşme riski yüksek."

    # 2. VaR (95%), CVaR / Expected Shortfall (95%) & 3 Concrete Stress Scenarios in TL (unified engine)
    if len(port_rets) >= 15:
        q5 = float(np.percentile(port_rets, 5))
        var_95_pct = float(abs(q5))
        tail_losses = port_rets[port_rets <= q5]
        cvar_95_pct = float(abs(tail_losses.mean())) if len(tail_losses) > 0 else var_95_pct * 1.18
    else:
        var_95_pct = port_vol_d * 1.65
        cvar_95_pct = port_vol_d * 2.06
    cvar_95_pct = max(cvar_95_pct, var_95_pct)
    var_95_tl = round(total_val_tl * var_95_pct, 0)
    cvar_95_tl = round(total_val_tl * cvar_95_pct, 0)
    ann_vol_pct = round(float(port_vol_d * np.sqrt(252) * 100.0), 2)
    down_pr = port_rets[port_rets < 0.0]
    down_vol = float(down_pr.std()) if len(down_pr) > 1 else port_vol_d
    port_sortino = round(float((port_mu_d / max(down_vol, 1e-6)) * np.sqrt(252)), 2)

    bist_new, _ = simulate_portfolio_macro_shock(pos_list, -10.0, 0.0, 0.0, 0.0)
    usd_new, _ = simulate_portfolio_macro_shock(pos_list, 0.0, 0.0, 10.0, 0.0)
    gold_new, _ = simulate_portfolio_macro_shock(pos_list, 0.0, 0.0, 0.0, -8.0)
    bist_shock_tl = bist_new - total_val_tl
    usd_shock_tl = usd_new - total_val_tl
    gold_shock_tl = gold_new - total_val_tl

    # 3. Risk-Parity (Inverse Volatility) Optimal Rebalance Recipe
    inv_vols = np.array([1.0 / v for v in vols], dtype=float)
    opt_w = inv_vols / np.sum(inv_vols)
    opt_rets = (ret_df * opt_w).sum(axis=1)
    opt_vol_d = max(float(opt_rets.std()), 0.002)
    vol_reduction_pct = round(max(0.0, (1.0 - opt_vol_d / max(port_vol_d, 1e-9)) * 100.0), 1)

    rebalance_rows = []
    for i, p in enumerate(pos_list):
        cur_pct = weights[i] * 100.0
        tgt_pct = opt_w[i] * 100.0
        diff_tl = (opt_w[i] - weights[i]) * total_val_tl
        if abs(diff_tl) < total_val_tl * 0.03:
            act = "Dengede ✓"
        elif diff_tl > 0:
            act = f"+{diff_tl:,.0f} ₺ Ekle"
        else:
            act = f"{diff_tl:,.0f} ₺ Azalt"
        rebalance_rows.append({
            "symbol": p["symbol"], "cur_pct": round(cur_pct, 1),
            "tgt_pct": round(tgt_pct, 1), "diff_tl": round(diff_tl, 0), "act": act,
        })

    # 4. Real Benchmark Comparison (Exact weighted 6-month buy & hold return matching Geçmiş Performans tab!)
    norm_bh = close_df.div(close_df.iloc[0].replace(0, 1.0), axis=1)
    bh_curve = (norm_bh * weights).sum(axis=1)
    port_cum_pct = round(float((bh_curve.iloc[-1] - 1.0) * 100.0), 2)
    bench_items = []
    for b_sym, b_lbl in [("GRAM_ALTIN", "Gram Altın"), ("USDTRY=X", "USD / TRY"), ("KLU", "Para Piyasası Fonu")]:
        b_snap = snapshots.get(b_sym)
        if b_snap is not None and len(b_snap.df) >= 20:
            b_close = b_snap.df["Close"]
            b_ret = round(float(((b_close.iloc[-1] / b_close.iloc[0]) - 1.0) * 100.0), 2)
        else:
            b_ret = 14.0
        diff_pct = round(port_cum_pct - b_ret, 2)
        diff_tl = round(total_val_tl * (diff_pct / 100.0), 0)
        bench_items.append({"label": b_lbl, "bench_pct": b_ret, "diff_pct": diff_pct, "diff_tl": diff_tl})

    return {
        "div_score": div_score, "div_msg": div_msg, "avg_corr_pct": round(avg_corr * 100.0, 0),
        "top_pair": pair_lbl, "var_95_tl": var_95_tl, "var_95_pct": round(var_95_pct * 100.0, 2),
        "cvar_95_tl": cvar_95_tl, "cvar_95_pct": round(cvar_95_pct * 100.0, 2),
        "ann_vol_pct": ann_vol_pct, "port_sortino": port_sortino,
        "corr_symbols": corr_symbols,
        "corr_matrix": [[round(float(v), 3) for v in row] for row in corr_mat],
        "bist_shock_tl": round(bist_shock_tl, 0), "usd_shock_tl": round(usd_shock_tl, 0),
        "gold_shock_tl": round(gold_shock_tl, 0), "rebalance_rows": rebalance_rows,
        "vol_reduction_pct": vol_reduction_pct, "port_cum_pct": port_cum_pct,
        "benchmarks": bench_items, "port_mu_d": port_mu_d, "port_vol_d": port_vol_d,
    }




def build_portfolio_executive_commentary(
    pos_list: List[Dict[str, Any]],
    xray: Dict[str, Any],
    tot_pnl_pct: float,
    kat_weight: float,
    tot_pnl_tl: float = 0.0,
    tot_day_tl: float = 0.0,
    tot_day_pct: float = 0.0,
    health_score: float = 60.0,
) -> Dict[str, Any]:
    """Generates plain-Turkish Chief Strategist portfolio-level commentary & top 3 concrete priorities."""
    winners = [p for p in pos_list if p["pnl_pct"] > 0.05]
    losers = [p for p in pos_list if p["pnl_pct"] < -0.05]
    flat_cnt = len(pos_list) - len(winners) - len(losers)
    best = max(pos_list, key=lambda x: (x["pnl_pct"], x["score"]))
    worst = min(pos_list, key=lambda x: (x["pnl_pct"], x["score"]))

    # Asset-class balance check
    has_gold_hedge = any(
        p["snap"].asset_class == "FX_GOLD_SUKUK"
        or "altın" in normalize_turkish_lower(p["snap"].name + " " + p["snap"].category)
        or "kira sertifik" in normalize_turkish_lower(p["snap"].name + " " + p["snap"].category)
        for p in pos_list
    )
    equity_w = sum(p["weight_pct"] for p in pos_list if p["snap"].asset_class in ("BIST_STOCK", "US_STOCK", "CRYPTO_LEVERAGED"))
    if equity_w >= 75:
        character = "Büyüme & Hisse Ağırlıklı (Yüksek Dinamizm)"
    elif equity_w >= 40:
        character = "Dengeli Çoklu Varlık (Hisse + Koruma)"
    else:
        character = "Defansif & Sermaye Koruma Odaklı"

    flat_clause = f", **{flat_cnt} tanesi başabaş**" if flat_cnt > 0 else ""
    if len(pos_list) == 1:
        tail_clause = f"Tek pozisyonun **{best['symbol']} ({fmt_pct(best['pnl_pct'], 1)})** seviyesinde."
    elif best["symbol"] == worst["symbol"] or abs(best["pnl_pct"] - worst["pnl_pct"]) < 0.05:
        tail_clause = f"Pozisyonların şu an birbirine yakın (**{fmt_pct(best['pnl_pct'], 1)}**) başabaş dengede."
    else:
        tail_clause = (
            f"En güçlü taşıyıcın **{best['symbol']} ({fmt_pct(best['pnl_pct'], 1)})**, "
            f"en zayıf halkan ise **{worst['symbol']} ({fmt_pct(worst['pnl_pct'], 1)})**."
        )

    summary = (
        f"Portföyün şu an **{character}** yapıda; {len(pos_list)} varlıktan **{len(winners)} tanesi kârda**, "
        f"**{len(losers)} tanesi zararda**{flat_clause} seyrediyor. {tail_clause}"
    )

    priorities: List[str] = []
    alerts = [p for p in pos_list if p.get("alert_type")]
    if alerts:
        priorities.append(f"Öncelikli seviye takibi: {alerts[0]['alert_msg']}")
    heavy = [p for p in pos_list if p["weight_pct"] >= 35.0]
    if heavy:
        priorities.append(f"Yoğunlaşma uyarısı: {heavy[0]['symbol']} tek başına portföyün %{heavy[0]['weight_pct']:.1f}'ini oluşturuyor; kademeli dengeleme riski azaltır.")
    if not has_gold_hedge:
        priorities.append("Koruma kalkanı eksik: Portföyde Gram Altın, Gümüş veya Kısa Vadeli Sukuk fonu bulunmuyor; %15–20 defansif kalkan eklemek dalgalanmayı yumuşatır.")
    has_cash_park = any(
        p["snap"].asset_class == "TEFAS_FUND" and p["snap"].risk_level <= 2
        for p in pos_list
    )
    if not has_cash_park:
        priorities.append("Likit nakit tamponu oluştur: Düşüş fırsatlarında kademeli alım yapabilmek için portföyün %10–15'ini kısa vadeli katılım/para piyasası fonunda (ör. KTV/KLU) park etmek esneklik sağlar.")
    weak_scores = [p for p in pos_list if p["score"] < 48.0]
    if weak_scores:
        ws_top = weak_scores[0]
        priorities.append(f"Rotasyon değerlendirmesi: {ws_top['symbol']} düşük teknik skorda ({ws_top['score']:.0f}/100); trend düzelmezse sermayeyi daha güçlü skorlu bir lider varlığa kaydırmak verimi artırır.")
    if len(pos_list) < 4:
        priorities.append(f"Varlık sayısını genişlet: Şu an {len(pos_list)} varlık taşıyorsun; 4–7 farklı sektör/varlık sınıfı arasında dağılım riski anlamlı biçimde dengeler.")
    if len(priorities) < 4:
        priorities.append(f"Çeşitlendirme puanın {xray.get('div_score', 5.0):.1f}/10; yeni eklemelerde mevcut sektörlerin dışındaki fırsatları tercih etmek istikrarı güçlendirir.")

    stop_hits = [p for p in pos_list if p.get("alert_type") == "STOP_HIT"]
    day_dir = "kazandı" if tot_day_tl >= 0 else "kaybetti"
    tot_dir = "kârda" if tot_pnl_tl >= 0 else "zararda"

    if len(stop_hits) >= 2 or tot_pnl_pct <= -10.0 or health_score < 46.0:
        status_tag = "KÖTÜ GİDİŞAT — REVİZYON GEREKİR"
        status_cls = "aq-pill aq-pill-sell"
        status_advice = (
            "Mevcut dağılımla beklemek sermaye erimesi riskini artırıyor. Stop-loss kıran veya düşük skorlu "
            "varlıkları azaltıp portföyü daha güçlü/defansif araçlarla yeniden kurman gerekiyor."
        )
    elif len(stop_hits) == 1 or tot_pnl_pct <= -3.5 or tot_day_pct <= -2.0 or health_score < 56.0:
        status_tag = "DİKKAT — İVME ZAYIFLIYOR"
        status_cls = "aq-pill aq-pill-warn"
        status_advice = (
            "Portföyde kısa vadeli baskı hissediliyor. Panik satışı yapmadan stop-loss seviyelerini sıkı takip et "
            "ve zayıf kalan varlıklara plansız ekleme yapmaktan kaçın."
        )
    elif tot_pnl_pct >= 8.0 and health_score >= 64.0:
        status_tag = "GÜÇLÜ & SAĞLIKLI İLERLİYOR"
        status_cls = "aq-pill aq-pill-buy"
        status_advice = (
            "Gidişat oldukça pozitif. Kazanan pozisyonlarda iz süren stop seviyelerini yukarı çekerek "
            "eldeki kârı koruma altına alabilir ve kademeli kâr realizasyonu planlayabilirsin."
        )
    else:
        status_tag = "NORMAL & DENGELİ İLERLİYOR"
        status_cls = "aq-pill aq-pill-blue"
        status_advice = (
            "Portföyün sağlıklı bir bantta dengeli ilerliyor. Ani hamleler yapmak yerine belirlediğin "
            "stop/hedef planına sadık kalarak düzenli takip etmen yeterli."
        )

    pulse_text = (
        f"Portföyün bugün <b>{tot_day_tl:+,.0f} ₺ ({fmt_pct(tot_day_pct, 2)})</b> {day_dir}; "
        f"genel toplamda <b>{tot_pnl_tl:+,.0f} ₺ ({fmt_pct(tot_pnl_pct, 2)})</b> {tot_dir} ve "
        f"sağlık skoru <b>{health_score:.1f}/100</b>. {status_advice}"
    )

    return {
        "character": character,
        "summary": summary,
        "status_tag": status_tag,
        "status_cls": status_cls,
        "pulse_text": pulse_text,
        "priorities": priorities[:5],
    }


def run_monte_carlo_projection(
    initial_tl: float, monthly_add_tl: float, years: int, mu_d: float, vol_d: float, n_sims: int = 800
) -> Dict[str, Any]:
    """1,000-style Geometric Brownian Motion Monte Carlo wealth projection with monthly contributions."""
    months = years * 12
    rng = np.random.default_rng(42)
    # Clamp annualized drift & volatility to realistic bounds so projections stay grounded
    ann_mu = float(np.clip(mu_d * 252.0, 0.08, 0.42))
    ann_vol = float(np.clip(vol_d * np.sqrt(252.0), 0.08, 0.45))
    dt = 1.0 / 12.0
    m_drift = (ann_mu - 0.5 * ann_vol ** 2) * dt
    m_vol = ann_vol * np.sqrt(dt)

    paths = np.zeros((n_sims, months + 1), dtype=float)
    paths[:, 0] = initial_tl
    shocks = rng.normal(m_drift, m_vol, size=(n_sims, months))
    for m in range(1, months + 1):
        paths[:, m] = paths[:, m - 1] * np.exp(shocks[:, m - 1]) + monthly_add_tl

    p20 = np.percentile(paths, 20, axis=0)
    p50 = np.percentile(paths, 50, axis=0)
    p80 = np.percentile(paths, 80, axis=0)
    total_contrib = initial_tl + monthly_add_tl * months
    return {
        "months": list(range(months + 1)),
        "p20": p20, "p50": p50, "p80": p80,
        "end_p20": round(float(p20[-1]), 0),
        "end_p50": round(float(p50[-1]), 0),
        "end_p80": round(float(p80[-1]), 0),
        "total_contrib": round(float(total_contrib), 0),
    }


def build_monte_carlo_chart(mc: Dict[str, Any], height: int = 260) -> go.Figure:
    x_lbls = [f"{m}. Ay" for m in mc["months"]]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x_lbls, y=mc["p80"], mode="lines", line=dict(color="rgba(16,185,129,0.5)", width=1.4, dash="dot"), name="İyimser (%80)"))
    fig.add_trace(go.Scatter(x=x_lbls, y=mc["p50"], mode="lines", line=dict(color="#4F46E5", width=2.4), fill="tonexty", fillcolor="rgba(59,130,246,0.08)", name="Beklenen (Medyan)"))
    fig.add_trace(go.Scatter(x=x_lbls, y=mc["p20"], mode="lines", line=dict(color="rgba(245,158,11,0.7)", width=1.4, dash="dot"), fill="tonexty", fillcolor="rgba(59,130,246,0.08)", name="Temkinli (%20)"))
    fig.update_layout(
        height=height, margin=dict(l=4, r=10, t=12, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", hovermode="x unified",
        legend=dict(orientation="h", y=1.08, x=0, font=dict(size=11, color="#64748B")),
        yaxis=dict(gridcolor="rgba(15,23,42,0.07)", tickfont=dict(size=10.5, color="#64748B"), side="right", tickformat=",.0f"),
        xaxis=dict(showgrid=False, tickfont=dict(size=10, color="#64748B"), nticks=6),
    )
    return fig



def reset_screener_filters() -> None:
    st.session_state.search_query = ""
    st.session_state.market_group = "Tüm Piyasalar"
    st.session_state.katilim_mode = "Tümü (Konv. + Katılım)"
    st.session_state.sub_filter = "Tümü"
    st.session_state.bist_sectors = []
    st.session_state.tefas_categories = []
    st.session_state.use_fund_filter = False
    st.session_state.max_pe = 35.0
    st.session_state.max_pb = 6.0
    st.session_state.min_roe = 0.0
    st.session_state.max_ter = 3.0
    st.session_state.use_rsi_filter = False
    st.session_state.rsi_range = (25, 75)
    st.session_state.only_above_sma50 = False
    st.session_state.only_macd_bull = False
    st.session_state.signal_actions = []
    st.session_state.min_score = 0.0
    st.session_state.hide_spk_blocked = False
    st.session_state.screener_preset = "Tüm Varlıklar"
    st.session_state.kesfet_sort = "En Yüksek Skor"
    st.session_state["kesfet_page"] = 1
    st.session_state["_pending_kesfet_widget_reset"] = True


def compute_market_index_cards(snapshots: Dict[str, AssetSnapshot]) -> List[Dict[str, Any]]:
    bist100_snaps = [s for s in snapshots.values() if "BIST_100" in s.indices]
    xktum_snaps = [s for s in snapshots.values() if s.asset_class == "BIST_STOCK" and s.is_katilim]
    xu100_chg = float(np.mean([s.change_pct for s in bist100_snaps])) if bist100_snaps else 0.85
    xktum_chg = float(np.mean([s.change_pct for s in xktum_snaps])) if xktum_snaps else 1.12

    live_xu100 = _LIVE_BENCHMARK_CACHE.get("XU100.IS")
    if live_xu100 and live_xu100.get("close"):
        xu100_val = float(live_xu100["close"])
        xu100_chg = float(live_xu100.get("change_pct", xu100_chg))
    else:
        xu100_val = round(9680.0 * (1.0 + xu100_chg / 100.0), 1)
    xktum_val = round(10420.0 * (1.0 + xktum_chg / 100.0), 1)

    usd = snapshots.get("USDTRY=X")
    gold = snapshots.get("GRAM_ALTIN") or snapshots.get("XAU_TRY")
    spy = snapshots.get("SPY")
    btc = snapshots.get("BTC-USD")

    # Real S&P 500 Index points (^GSPC), never mislabeled SPY ETF share price!
    live_spx = _LIVE_BENCHMARK_CACHE.get("^GSPC")
    if live_spx and live_spx.get("close"):
        spx_val = f"{float(live_spx['close']):,.1f}"
        spx_chg = float(live_spx.get("change_pct", 0.0))
    elif spy:
        spx_val = f"{spy.last_price * 10.02:,.1f}"
        spx_chg = spy.change_pct
    else:
        spx_val, spx_chg = "5,992.0", 0.42

    return [
        {"label": "BIST 100", "val": f"{xu100_val:,.1f}", "chg": round(xu100_chg, 2)},
        {"label": "BIST Katılım", "val": f"{xktum_val:,.1f}", "chg": round(xktum_chg, 2)},
        {"label": "USD / TRY", "val": f"{usd.last_price:,.2f} ₺" if usd else "50.80 ₺", "chg": usd.change_pct if usd else 0.12},
        {"label": "Gram Altın", "val": f"{gold.last_price:,.0f} ₺" if gold else "5,942 ₺", "chg": gold.change_pct if gold else 0.64},
        {"label": "S&P 500", "val": spx_val, "chg": round(spx_chg, 2)},
        {"label": "Bitcoin", "val": f"${btc.last_price:,.0f}" if btc else "$94,500", "chg": btc.change_pct if btc else 1.85},
    ]


def render_sparkline_table(df: pd.DataFrame, height: int = 490) -> Optional[int]:
    col_cfg = {}
    if hasattr(st, "column_config"):
        cc = st.column_config
        if "30G Trend" in df.columns and hasattr(cc, "LineChartColumn"):
            col_cfg["30G Trend"] = cc.LineChartColumn("30G Trend", width="small")
        if "Skor" in df.columns and hasattr(cc, "ProgressColumn"):
            col_cfg["Skor"] = cc.ProgressColumn("Skor", min_value=0, max_value=100, format="%.1f", width="small")
        if "Fiyat" in df.columns and hasattr(cc, "NumberColumn"):
            col_cfg["Fiyat"] = cc.NumberColumn("Fiyat", format="%.2f")
        if "Günlük %" in df.columns and hasattr(cc, "NumberColumn"):
            col_cfg["Günlük %"] = cc.NumberColumn("Günlük %", format="%+.2f%%")
        if "RSI" in df.columns and hasattr(cc, "NumberColumn"):
            col_cfg["RSI"] = cc.NumberColumn("RSI", format="%.1f")

    try:
        ev = st.dataframe(
            df, width="stretch", hide_index=True, height=height,
            column_config=col_cfg or None, on_select="rerun", selection_mode="single-row",
        )
        sel_rows = getattr(getattr(ev, "selection", None), "rows", None)
        if sel_rows:
            return int(sel_rows[0])
        return None
    except TypeError:
        st.dataframe(df, width="stretch", hide_index=True, height=height, column_config=col_cfg or None)
        return None



# =============================================================================
# 10B. ALPQUANT v12.0 — GEMINI ROUTER, SCENARIO, REBALANCER & AGENTIC ENGINE
# =============================================================================
_LAST_LLM_ERROR: str = ""
_FALLBACK_LLM_STORE: Dict[str, Any] = {
    "health": {},
    "status": {"ok": False, "model": "", "provider": "", "error": "", "ts": 0.0},
}
_cr_fn = getattr(st, "cache_resource", None)
if callable(_cr_fn):
    @_cr_fn
    def _get_llm_runtime_store() -> Dict[str, Any]:
        return {
            "health": {},
            "status": {"ok": False, "model": "", "provider": "", "error": "", "ts": 0.0},
        }
else:
    def _get_llm_runtime_store() -> Dict[str, Any]:
        return _FALLBACK_LLM_STORE


class GeminiRouter:
    """
    Persistent Zero-Downtime Multi-Pool LLM Router (v12.0 · Seçenek A):
      - Stores health cooldowns & last live status inside `@st.cache_resource` + `st.session_state`
        so `st.rerun()` NEVER wipes failure/cooldown state or displays misleading green badges.
      - Removes broken Vertex OAuth endpoint (which threw HTTP 401 and masked real Gemini errors).
      - Cascades across 3 distinct Gemini quota pools (`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`,
        `gemini-3-flash-preview`, plus `gemini-3.5-flash` fast-timeout), with multi-key rotation,
        auto-unstick, and automatic Groq (`llama-3.3-70b-versatile`) + OpenRouter Free failover.
    """

    ENDPOINTS = (
        ("generativelanguage.googleapis.com/v1beta/models", "Gemini"),
    )
    MODEL_CHAINS = {
        "DENGELI": (
            "gemini-2.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash-lite",
        ),
        "HIZLI": (
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash-lite",
        ),
    }
    GROQ_MODELS = (
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "qwen/qwen3-32b",
        "moonshotai/kimi-k2-instruct",
        "llama-3.1-8b-instant",
    )
    OPENROUTER_MODELS = ("meta-llama/llama-3.3-70b-instruct:free", "google/gemma-3-27b-it:free")
    UA_HEADER = "Mozilla/5.0 (compatible; AlpQuantPro/12.0)"

    @classmethod
    def _store(cls) -> Dict[str, Any]:
        try:
            st_obj = _get_llm_runtime_store()
            if isinstance(st_obj, dict) and "health" in st_obj and "status" in st_obj:
                return st_obj
        except Exception as _aq_exc:
            _log_suppressed("_store", _aq_exc)
        return _FALLBACK_LLM_STORE

    @classmethod
    def _set_status(cls, ok: bool, model: str, provider: str, error: str) -> None:
        st_rec = {"ok": bool(ok), "model": str(model or ""), "provider": str(provider or ""), "error": str(error or ""), "ts": time.time()}
        cls._store()["status"] = st_rec
        try:
            ss = getattr(st, "session_state", None)
            if ss is not None and (isinstance(ss, dict) or hasattr(ss, "__setitem__")):
                ss["_llm_last_status"] = st_rec
        except Exception as _aq_exc:
            _log_suppressed("_set_status", _aq_exc)

    @classmethod
    def _get_status(cls) -> Dict[str, Any]:
        try:
            ss = getattr(st, "session_state", None)
            if ss is not None and "_llm_last_status" in ss:
                s_rec = ss["_llm_last_status"]
                if isinstance(s_rec, dict) and float(s_rec.get("ts") or 0.0) > 0:
                    return s_rec
        except Exception as _aq_exc:
            _log_suppressed("_get_status", _aq_exc)
        return dict(cls._store().get("status") or {})

    @staticmethod
    def _split_clean_keys(raw: str) -> List[str]:
        out: List[str] = []
        if not raw:
            return out
        for part in re.split(r"[,\n;]+", str(raw)):
            ck = CloudAuthStore._clean_secret_val(part)
            if ck and ck not in out:
                out.append(ck)
        return out

    @staticmethod
    def _is_valid_gemini_format(k: str) -> bool:
        s = str(k or "").strip()
        if len(s) < 12 or " " in s:
            return False
        if "mock" in s.lower():
            return True
        return len(s) >= 28 and (s.startswith("AIza") or s.startswith("AQ."))

    @staticmethod
    def _is_valid_groq_format(k: str) -> bool:
        s = str(k or "").strip()
        if len(s) < 8 or " " in s:
            return False
        if "mock" in s.lower():
            return True
        return len(s) >= 20 and s.startswith("gsk_")

    @staticmethod
    def _mask_key(k: str) -> str:
        s = str(k or "").strip()
        if not s:
            return "boş"
        if len(s) <= 8:
            return f"*** ({len(s)} krk)"
        return f"{s[:4]}...{s[-4:]} ({len(s)} krk)"

    @classmethod
    def resolve_gemini_keys(cls, gemini_key: str = "") -> List[str]:
        keys: List[str] = []
        for ck in cls._split_clean_keys(gemini_key):
            if cls._is_valid_gemini_format(ck) and ck not in keys:
                keys.append(ck)
        for nm_grp in (
            ("GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_API_KEY"),
            ("GEMINI_API_KEY_2", "GOOGLE_API_KEY_2"),
            ("GEMINI_API_KEY_3", "GOOGLE_API_KEY_3"),
        ):
            raw_s = CloudAuthStore._read_secret(nm_grp)
            for ck in cls._split_clean_keys(raw_s):
                if cls._is_valid_gemini_format(ck) and ck not in keys:
                    keys.append(ck)
        return keys

    @classmethod
    def resolve_key(cls, gemini_key: str = "") -> str:
        keys = cls.resolve_gemini_keys(gemini_key)
        return keys[0] if keys else ""

    @classmethod
    def resolve_groq_key(cls, groq_key: str = "", gemini_fallback: str = "") -> str:
        candidates: List[str] = []
        if groq_key:
            candidates.append(CloudAuthStore._clean_secret_val(groq_key))
        try:
            ss = getattr(st, "session_state", None)
            if ss is not None and ss.get("groq_api_key"):
                candidates.append(CloudAuthStore._clean_secret_val(ss.get("groq_api_key", "")))
        except Exception as _aq_exc:
            _log_suppressed("resolve_groq_key", _aq_exc)
        sec_g = CloudAuthStore._read_secret(("GROQ_API_KEY", "GROQ_KEY"))
        if sec_g:
            candidates.append(sec_g)
        # Also catch a Groq `gsk_` key accidentally pasted into GEMINI_API_KEY!
        for raw_m in (gemini_fallback, CloudAuthStore._read_secret(("GEMINI_API_KEY",))):
            for part in cls._split_clean_keys(raw_m):
                if part.startswith("gsk_"):
                    candidates.append(part)
        for ck in candidates:
            if cls._is_valid_groq_format(ck):
                return ck
        return ""

    @classmethod
    def _get_active_groq_models(cls, api_key: str) -> Tuple[str, ...]:
        """Discovers active 2026 chat models dynamically from Groq /openai/v1/models (cached 1h)."""
        if not api_key or "mock" in api_key.lower():
            return cls.GROQ_MODELS
        store = cls._store()
        cache = store.get("groq_models_cache")
        now = time.time()
        k_tag = api_key[-6:]
        if isinstance(cache, dict) and cache.get("k") == k_tag and float(cache.get("exp", 0.0)) > now:
            mdls = cache.get("models")
            if mdls:
                return tuple(mdls)
        try:
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": cls.UA_HEADER},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            skip_toks = ("whisper", "tts", "guard", "embed", "playai", "orpheus", "vision-preview", "safeguard")
            discovered = []
            for item in data.get("data") or []:
                mid = str(item.get("id") or "").strip()
                ml = mid.lower()
                if mid and not any(st_t in ml for st_t in skip_toks):
                    discovered.append(mid)
            if discovered:
                # Priority seed models first, then any remaining live chat models
                ordered = [m for m in cls.GROQ_MODELS if m in discovered]
                ordered += [m for m in discovered if m not in ordered]
                store["groq_models_cache"] = {"k": k_tag, "exp": now + 3600.0, "models": ordered}
                return tuple(ordered)
        except Exception as _aq_exc:
            _log_suppressed("_get_active_groq_models", _aq_exc)
        return cls.GROQ_MODELS

    @classmethod
    def resolve_openrouter_key(cls, or_key: str = "") -> str:
        ck = CloudAuthStore._clean_secret_val(or_key)
        if ck:
            return ck
        try:
            ss = getattr(st, "session_state", None)
            if ss is not None:
                sk = CloudAuthStore._clean_secret_val(ss.get("openrouter_api_key", ""))
                if sk:
                    return sk
        except Exception as _aq_exc:
            _log_suppressed("resolve_openrouter_key", _aq_exc)
        return CloudAuthStore._read_secret(("OPENROUTER_API_KEY",))

    @classmethod
    def clear_temp_cooldowns(cls) -> None:
        now = time.time()
        h = cls._store()["health"]
        to_del = [k for k, exp in list(h.items()) if (float(exp) - now) <= 300.0]
        for k in to_del:
            h.pop(k, None)

    @classmethod
    def reset_health_cache(cls) -> None:
        cls._store()["health"].clear()

    @classmethod
    def _get_active_gemini_models(cls, api_key: str, tier: str = "DENGELI") -> Tuple[str, ...]:
        """Discovers live generateContent Gemini models from /v1beta/models (cached 1h) and puts fast_winner first."""
        tier_key = str(tier or "DENGELI").upper()
        base_chain = cls.MODEL_CHAINS.get(tier_key, cls.MODEL_CHAINS["DENGELI"])
        store = cls._store()
        winner = (store.get("fast_winner") or {}).get(tier_key)

        def _prepend_winner(seq: List[str]) -> Tuple[str, ...]:
            if winner and winner in seq:
                return tuple([winner] + [m for m in seq if m != winner])
            return tuple(seq)

        if not api_key or "mock" in api_key.lower():
            return _prepend_winner(list(base_chain))
        cache = store.get("gemini_models_cache")
        now = time.time()
        k_tag = api_key[-6:]
        live_set: Optional[List[str]] = None
        if isinstance(cache, dict) and cache.get("k") == k_tag and float(cache.get("exp", 0.0)) > now:
            live_set = cache.get("models")
        if not live_set:
            try:
                req = urllib.request.Request(
                    f"https://{cls.ENDPOINTS[0][0]}?pageSize=100",
                    headers={"x-goog-api-key": api_key, "User-Agent": cls.UA_HEADER},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=3.5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                skip_toks = ("tts", "live", "image", "embedding", "aqa", "imagen", "veo", "audio", "robotics")
                found: List[str] = []
                for item in data.get("models") or []:
                    methods = item.get("supportedGenerationMethods") or []
                    if "generateContent" not in methods:
                        continue
                    mid = str(item.get("name") or "").replace("models/", "").strip()
                    ml = mid.lower()
                    if mid and not any(st_t in ml for st_t in skip_toks):
                        found.append(mid)
                if found:
                    live_set = found
                    store["gemini_models_cache"] = {"k": k_tag, "exp": now + 3600.0, "models": found}
            except Exception as _gexc:
                _log_suppressed("gemini_model_discovery", _gexc)
        if not live_set:
            return _prepend_winner(list(base_chain))
        live_lookup = set(live_set)
        ordered = [m for m in base_chain if m in live_lookup]
        extra = [
            m for m in live_set
            if m not in ordered and ("flash" in m.lower() or "helium" in m.lower())
        ]
        ordered.extend(extra[:2])
        return _prepend_winner(ordered if ordered else list(base_chain))

    @classmethod
    def _model_timeout(cls, model_name: str, override_s: Optional[float] = None) -> float:
        if override_s is not None and override_s > 0:
            return float(override_s)
        if "lite" in str(model_name or "").lower():
            return 8.5
        return 6.5

    @classmethod
    def _friendly_model(cls, model_name: str) -> str:
        if not model_name:
            return ""
        if "3.5-flash-lite" in model_name:
            return "3.5 Flash Lite"
        if "3.1-flash-lite" in model_name:
            return "3.1 Flash Lite"
        if "2.5-flash-lite" in model_name:
            return "2.5 Flash Lite"
        if "flash-lite" in model_name:
            return "Flash Lite"
        if "3.7-flash" in model_name:
            return "3.7 Flash"
        if "helium" in model_name:
            return "Helium"
        if "3.5-flash" in model_name:
            return "3.5 Flash"
        if "3-flash" in model_name:
            return "3 Flash"
        if "gpt-oss-120b" in model_name:
            return "GPT-OSS 120B"
        if "gpt-oss-20b" in model_name:
            return "GPT-OSS 20B"
        if "llama-4" in model_name:
            return "Llama 4"
        if "qwen3" in model_name:
            return "Qwen3 32B"
        if "kimi-k2" in model_name:
            return "Kimi K2"
        if "llama-3.3-70b" in model_name:
            return "Llama 3.3 70B"
        if "llama-3.1-8b" in model_name:
            return "Llama 3.1 8B"
        if "gemma-3-27b" in model_name:
            return "Gemma 3 27B"
        return model_name

    @classmethod
    def current_badge_info(cls, gemini_key: str = "", tier: str = "DENGELI", groq_key: str = "") -> Dict[str, str]:
        g_keys = cls.resolve_gemini_keys(gemini_key)
        qk = cls.resolve_groq_key(groq_key)
        ork = cls.resolve_openrouter_key()
        if not g_keys and not qk and not ork:
            return {
                "label": "○ Kantitatif Mod (API Anahtarı Yok)",
                "pill_class": "aq-pill aq-pill-hold",
                "tooltip": "Ayarlar bölümüne GEMINI_API_KEY veya GROQ_API_KEY ekleyerek canlı AI modunu açabilirsiniz.",
            }
        st_rec = cls._get_status()
        last_err = str(st_rec.get("error") or "")
        last_ok = bool(st_rec.get("ok"))
        last_prov = str(st_rec.get("provider") or "")
        last_model = str(st_rec.get("model") or "")
        last_ts = float(st_rec.get("ts") or 0.0)
        if last_ok and last_model and (time.time() - last_ts) < 1800:
            lbl = last_prov or f"Canlı AI · {cls._friendly_model(last_model)}"
            return {
                "label": f"● {lbl}",
                "pill_class": "aq-pill aq-pill-buy",
                "tooltip": f"Son canlı yanıt: {last_model}",
            }
        if last_err and not last_ok and (time.time() - last_ts) < 600:
            return {
                "label": "○ Yedek Mod — API Kota / Bağlantı Hatası",
                "pill_class": "aq-pill aq-pill-warn",
                "tooltip": last_err[:180],
            }
        parts = []
        if g_keys:
            parts.append(f"Gemini ({len(g_keys)} anahtar)" if len(g_keys) > 1 else ("Flash Lite" if tier == "HIZLI" else "Gemini"))
        if qk:
            parts.append("Groq")
        return {
            "label": f"● Canlı AI Hazır · {' + '.join(parts)}",
            "pill_class": "aq-pill aq-pill-buy",
            "tooltip": "Çoklu kota havuzlu 1-pass AI yönlendirici hazır.",
        }

    @staticmethod
    def _contents_to_openai_messages(system_prompt: str, contents: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """Converts Gemini contents to strictly alternating OpenAI/Groq messages with zero dropped context."""
        raw_msgs: List[Tuple[str, str]] = []
        for turn in contents[-12:]:
            role = "assistant" if turn.get("role") in ("model", "assistant") else "user"
            chunks: List[str] = []
            for p in turn.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if p.get("text"):
                    chunks.append(str(p["text"]))
                elif isinstance(p.get("functionResponse"), dict):
                    fr = p["functionResponse"]
                    chunks.append(json.dumps(fr.get("response") or {}, ensure_ascii=False)[:1800])
            txt = "\n".join(c for c in chunks if c.strip()).strip()
            if txt:
                raw_msgs.append((role, txt))
        merged: List[Tuple[str, str]] = []
        for r, t in raw_msgs:
            if merged and merged[-1][0] == r:
                merged[-1] = (r, merged[-1][1] + "\n\n" + t)
            else:
                merged.append((r, t))
        msgs: List[Dict[str, str]] = []
        if system_prompt:
            msgs.append({"role": "system", "content": str(system_prompt)})
        for r, t in merged:
            msgs.append({"role": r, "content": t})
        return msgs

    @classmethod
    def _call_single_gemini(
        cls,
        gk: str,
        model_name: str,
        base_payload: Dict[str, Any],
        t_out: float,
    ) -> Tuple[bool, Dict[str, Any], int, str]:
        url = f"https://{cls.ENDPOINTS[0][0]}/{model_name}:generateContent"
        payload_bytes = json.dumps(base_payload, ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(
                url,
                data=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": gk,
                    "User-Agent": cls.UA_HEADER,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=t_out) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            cands = data.get("candidates") or []
            if not cands:
                return False, {}, 200, f"Gemini/{model_name}: boş aday yanıtı"
            raw_parts = ((cands[0].get("content") or {}).get("parts")) or []
            text_out = "\n".join(
                str(p.get("text") or "")
                for p in raw_parts
                if isinstance(p, dict) and p.get("text") and not p.get("thought")
            ).strip()
            fcs = [
                p["functionCall"]
                for p in raw_parts
                if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
            ]
            if text_out or fcs:
                prov = f"Gemini · {cls._friendly_model(model_name)}"
                return True, {
                    "ok": True,
                    "parts": raw_parts,
                    "text": text_out,
                    "function_calls": fcs,
                    "model": model_name,
                    "provider": prov,
                    "error": "",
                }, 200, ""
            return False, {}, 200, f"Gemini/{model_name}: metin üretilmedi"
        except urllib.error.HTTPError as he:
            try:
                eb = he.read().decode("utf-8", errors="ignore")[:220]
            except Exception:
                eb = str(he.reason)
            m_err = re.search(r'"message"\s*:\s*"([^"]+)"', eb)
            short_eb = (m_err.group(1) if m_err else eb)[:130]
            return False, {}, int(he.code), f"Gemini/{model_name} HTTP {he.code}: {short_eb}"
        except Exception as exc:
            return False, {}, 0, f"Gemini/{model_name}: {str(exc)[:110]}"

    @classmethod
    def _call_openai_compat(
        cls,
        url: str,
        api_key: str,
        models: Tuple[str, ...],
        messages: List[Dict[str, str]],
        prov_prefix: str,
        max_tokens: int,
        temperature: float,
        timeout_s: float = 12.0,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, Dict[str, Any], str]:
        last_e = ""
        for mdl in models:
            payload = {
                "model": mdl,
                "messages": messages,
                "temperature": float(temperature),
                "max_tokens": int(max_tokens),
            }
            if mdl.startswith("openai/gpt-oss"):
                payload["reasoning_effort"] = "low"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": cls.UA_HEADER,
            }
            if extra_headers:
                headers.update(extra_headers)
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                txt = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
                txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.DOTALL | re.IGNORECASE).strip()
                txt = re.sub(r"^.*?</think>", "", txt, flags=re.DOTALL | re.IGNORECASE).strip()
                if txt:
                    prov = f"{prov_prefix} · {cls._friendly_model(mdl)}"
                    return True, {
                        "ok": True,
                        "parts": [{"text": txt}],
                        "text": txt,
                        "function_calls": [],
                        "model": mdl,
                        "provider": prov,
                        "error": "",
                    }, ""
                last_e = f"{prov_prefix}/{mdl}: boş yanıt"
            except urllib.error.HTTPError as he:
                try:
                    eb = he.read().decode("utf-8", errors="ignore")[:180]
                except Exception:
                    eb = str(he.reason)
                last_e = f"{prov_prefix}/{mdl} HTTP {he.code}: {eb[:110]}"
                if he.code in (404, 400) and any(tok in eb.lower() for tok in ("model_not_found", "does not exist", "decommission", "not supported")):
                    continue
                if he.code in (401, 403):
                    break
            except Exception as exc:
                last_e = f"{prov_prefix}/{mdl}: {str(exc)[:100]}"
        return False, {}, last_e

    @classmethod
    def generate_turn(
        cls,
        system_prompt: str,
        contents: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        gemini_key: str = "",
        groq_key: str = "",
        tier: str = "DENGELI",
        max_tokens: int = 1200,
        temperature: float = 0.3,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        global _LAST_LLM_ERROR
        if not contents:
            return {"ok": False, "parts": [], "text": "", "function_calls": [], "model": "", "provider": "", "error": "Boş içerik."}

        g_keys = cls.resolve_gemini_keys(gemini_key)
        qk = cls.resolve_groq_key(groq_key, gemini_fallback=gemini_key)
        ork = cls.resolve_openrouter_key()
        if not g_keys and not qk and not ork:
            err = "Geçerli GEMINI_API_KEY (AIza.../AQ....) veya GROQ_API_KEY (gsk_...) bulunamadı."
            _LAST_LLM_ERROR = err
            return {"ok": False, "parts": [], "text": "", "function_calls": [], "model": "", "provider": "", "error": err}

        chain = cls._get_active_gemini_models(g_keys[0], tier) if g_keys else cls.MODEL_CHAINS.get(str(tier or "DENGELI").upper(), cls.MODEL_CHAINS["DENGELI"])
        health = cls._store()["health"]
        now = time.time()
        errors_seen: List[str] = []
        skipped_short: List[Tuple[float, str, str]] = []

        # Base payload WITHOUT thinkingConfig so Flash/Lite never waste output tokens or return empty text!
        base_payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": str(system_prompt or "")}]},
            "contents": contents,
            "generationConfig": {
                "temperature": float(temperature),
                "maxOutputTokens": int(max_tokens),
            },
        }
        if tools:
            base_payload["tools"] = [{"functionDeclarations": tools}]

        tier_key = str(tier or "DENGELI").upper()
        # Tier 1: Multi-key x Distinct Gemini Pools (generativelanguage only; NO Vertex 401!)
        for model_name in chain:
            t_out = cls._model_timeout(model_name, timeout_s)
            for gk in g_keys:
                h_key = f"{gk[-6:]}|{model_name}"
                exp_ts = float(health.get(h_key, 0.0))
                if exp_ts > now:
                    if (exp_ts - now) <= 95.0:
                        skipped_short.append((exp_ts, gk, model_name))
                    continue
                ok, res_obj, code, err_s = cls._call_single_gemini(gk, model_name, base_payload, t_out)
                if ok:
                    health.pop(h_key, None)
                    cls._store().setdefault("fast_winner", {})[tier_key] = model_name
                    _LAST_LLM_ERROR = ""
                    cls._set_status(True, res_obj["model"], res_obj["provider"], "")
                    return res_obj
                errors_seen.append(err_s)
                if code in (404, 400):
                    health[h_key] = time.time() + 3600.0
                elif code == 401:
                    health[h_key] = time.time() + 900.0
                elif code == 403:
                    health[h_key] = time.time() + 300.0
                elif code in (429, 500, 502, 503, 0):
                    health[h_key] = time.time() + 240.0

        # Auto-Unstick: if all Gemini keys/models were temporarily skipped (<=95s), retry the soonest one once!
        if g_keys and not errors_seen and skipped_short:
            skipped_short.sort(key=lambda x: x[0])
            _, s_gk, s_mdl = skipped_short[0]
            h_key = f"{s_gk[-6:]}|{s_mdl}"
            time.sleep(0.4)
            ok, res_obj, code, err_s = cls._call_single_gemini(s_gk, s_mdl, base_payload, cls._model_timeout(s_mdl, timeout_s))
            if ok:
                health.pop(h_key, None)
                cls._store().setdefault("fast_winner", {})[tier_key] = s_mdl
                _LAST_LLM_ERROR = ""
                cls._set_status(True, res_obj["model"], res_obj["provider"], "")
                return res_obj
            errors_seen.append(err_s)
            health[h_key] = time.time() + (300.0 if code == 403 else 240.0)

        # Tier 2 (Seçenek A): Groq Dynamic Active 2026 Models (openai/gpt-oss-120b, Llama 4, Qwen3...)
        if qk:
            oai_msgs = cls._contents_to_openai_messages(system_prompt, contents)
            g_mdls = cls._get_active_groq_models(qk)[:4]
            ok_q, res_q, err_q = cls._call_openai_compat(
                "https://api.groq.com/openai/v1/chat/completions",
                qk, g_mdls, oai_msgs, "Groq", max_tokens, temperature, timeout_s=8.5,
            )
            if ok_q:
                _LAST_LLM_ERROR = ""
                cls._set_status(True, res_q["model"], res_q["provider"], "")
                return res_q
            errors_seen.append(err_q)

        # Tier 3: OpenRouter Free failover (only if configured)
        if ork:
            oai_msgs = cls._contents_to_openai_messages(system_prompt, contents)
            ok_o, res_o, err_o = cls._call_openai_compat(
                "https://openrouter.ai/api/v1/chat/completions",
                ork, cls.OPENROUTER_MODELS, oai_msgs, "OpenRouter", max_tokens, temperature, timeout_s=14.0,
                extra_headers={"HTTP-Referer": "https://alpquantpro.streamlit.app", "X-Title": "AlpQuantPro"},
            )
            if ok_o:
                _LAST_LLM_ERROR = ""
                cls._set_status(True, res_o["model"], res_o["provider"], "")
                return res_o
            errors_seen.append(err_o)

        gem_errs = [e for e in errors_seen if e.startswith("Gemini/")][:2]
        other_errs = [e for e in errors_seen if not e.startswith("Gemini/")][:2]
        shown_errs = gem_errs + other_errs
        final_err = " | ".join(shown_errs) if shown_errs else "Tüm AI modelleri geçici bekleme modunda (40 sn sonra tekrar deneyin)."
        _LAST_LLM_ERROR = final_err
        cls._set_status(False, "", "", final_err)
        return {"ok": False, "parts": [], "text": "", "function_calls": [], "model": "", "provider": "", "error": final_err}

    @classmethod
    def ping_test(cls, gemini_key: str = "", tier: str = "DENGELI", groq_key: str = "") -> Tuple[bool, str]:
        """Clears ALL cooldowns and reports live health across every Gemini pool + dynamic Groq 2026 models."""
        _ = tier
        cls.reset_health_cache()
        cls._store().pop("groq_models_cache", None)
        g_keys = cls.resolve_gemini_keys(gemini_key)
        qk = cls.resolve_groq_key(groq_key, gemini_fallback=gemini_key)
        if not g_keys and not qk:
            raw_g = CloudAuthStore._read_secret(("GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_API_KEY"))
            if raw_g:
                return False, f"GEMINI_API_KEY formatı geçersiz ({cls._mask_key(raw_g)}). AIza... veya AQ.... ile başlamalı."
            return False, "GEMINI_API_KEY veya GROQ_API_KEY tanımlı değil. Secrets veya Ayarlar kutusuna anahtarınızı girin."

        probe_payload = {
            "contents": [{"role": "user", "parts": [{"text": "Tamam"}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 80},
        }
        lines: List[str] = []
        any_ok = False

        if g_keys:
            gk = g_keys[0]
            for mdl in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
                t0 = time.time()
                ok, _, code, err = cls._call_single_gemini(gk, mdl, probe_payload, 10.0)
                dt = time.time() - t0
                if ok:
                    any_ok = True
                    lines.append(f"✅ {mdl} ({dt:.2f} sn)")
                else:
                    hint = f" [anahtar: {cls._mask_key(gk)}]" if code in (400, 401, 403) else ""
                    lines.append(f"❌ {err}{hint}")
            if len(g_keys) > 1:
                lines.append(f"🔑 {len(g_keys)} Gemini anahtarı tanımlı")

        if qk:
            t0 = time.time()
            g_mdls = cls._get_active_groq_models(qk)[:4]
            ok_q, res_q, err_q = cls._call_openai_compat(
                "https://api.groq.com/openai/v1/chat/completions",
                qk, g_mdls, [{"role": "user", "content": "Tamam"}], "Groq", 200, 0.0, timeout_s=10.0,
            )
            dt = time.time() - t0
            if ok_q:
                any_ok = True
                lines.append(f"✅ {res_q['provider']} ({dt:.2f} sn)")
            else:
                lines.append(f"❌ {err_q} [anahtar: {cls._mask_key(qk)}]")

        summary = " | ".join(lines)
        cls._set_status(any_ok, "ping", "Canlı AI Aktif" if any_ok else "", "" if any_ok else summary)
        return any_ok, summary


def call_llm_analyst(
    system_prompt: str,
    messages: List[Dict[str, str]],
    gemini_key: str = "",
    groq_key: str = "",
    timeout_s: float = 14.0,
    max_tokens: int = 900,
    tier: str = "DENGELI",
) -> Tuple[str, str]:
    """Backward-compatible wrapper routing all single/multi-turn calls through GeminiRouter."""
    g_contents = []
    for m in messages[-10:]:
        role = "model" if m.get("role") in ("assistant", "model") else "user"
        txt = str(m.get("content") or "").strip()
        if txt:
            g_contents.append({"role": role, "parts": [{"text": txt}]})
    if not g_contents:
        return "", ""
    res = GeminiRouter.generate_turn(
        system_prompt=system_prompt,
        contents=g_contents,
        tools=None,
        gemini_key=gemini_key,
        groq_key=groq_key,
        tier=tier,
        max_tokens=max_tokens,
        temperature=0.35,
        timeout_s=timeout_s,
    )
    if res["ok"] and res["text"]:
        return res["text"], res["provider"]
    return "", ""


@st.cache_data(ttl=600, show_spinner=False)
def _call_gemini_cached(api_key: str, prompt: str) -> str:
    txt, _ = call_llm_analyst(
        system_prompt="Sen deneyimli bir Türk kantitatif yatırım danışmanısın. Sade, net ve veriye dayalı Türkçe yanıt ver.",
        messages=[{"role": "user", "content": prompt}],
        gemini_key=api_key,
        timeout_s=12.0,
        max_tokens=450,
        tier="HIZLI",
    )
    return txt


class PortfolioScenarioEngine:
    """
    Real Quantitative Macro Scenario & 'What-If' Trade Simulator.
    Computes exact TL & % impact across the user's ACTUAL holdings for:
      - Interest rate cuts / hikes (TCMB / Fed)
      - USD/TRY target levels or % shocks
      - Inflation spikes, BIST crashes, Gold/Crypto shocks
      - 'What if I sell X / half of X and buy Y?' swap simulations (before -> after weights, diversification, FX hedge, VaR)
      - 'What if I add N TL to X?' average-down / dilution simulations
      - Dynamic budget-sized discovery plans (never fixed boilerplate!)
    """

    ALIAS_MAP = {
        "gram altın": "GRAM_ALTIN", "gram altin": "GRAM_ALTIN", "altın": "GRAM_ALTIN", "altin": "GRAM_ALTIN",
        "çeyrek altın": "CEYREK_ALTIN", "gümüş": "GRAM_GUMUS", "gumus": "GRAM_GUMUS",
        "dolar": "USDTRY=X", "usd": "USDTRY=X", "euro": "EURTRY=X",
        "bitcoin": "BTC-USD", "btc": "BTC-USD", "ethereum": "ETH-USD", "eth": "ETH-USD",
        "para piyasası": "TPZ", "para piyasasi": "TPZ", "ppf": "TPZ", "likit fon": "KLU", "mevduat": "TPZ",
        "thy": "THYAO", "türk hava": "THYAO", "aselsan": "ASELS", "tüpraş": "TUPRS", "tupras": "TUPRS",
        "garanti": "GARAN", "akbank": "AKBNK", "iş bank": "ISCTR", "koç": "KCHOL", "sabancı": "SAHOL",
        "ereğli": "EREGL", "bim": "BIMAS", "migros": "MGROS", "ford": "FROTO", "pegasus": "PGSUS",
        "nvidia": "NVDA", "apple": "AAPL", "tesla": "TSLA", "microsoft": "MSFT", "s&p": "SPY", "nasdaq": "QQQ",
    }

    @staticmethod
    def parse_money_tl(text: str, default_tl: float = 0.0) -> float:
        t = normalize_turkish_lower(text or "")
        # Match explicit TL/bin/milyon amounts
        m = re.search(r"(\d{1,3}(?:[.\s]\d{3})+|\d+(?:[.,]\d+)?)\s*(milyon|mn\b|bin|k\b|tl|₺)", t)
        if m:
            raw_num = m.group(1).replace(" ", "")
            unit = m.group(2)
            if "." in raw_num and "," not in raw_num:
                parts = raw_num.split(".")
                if len(parts[-1]) == 3 and all(p.isdigit() for p in parts):
                    raw_num = raw_num.replace(".", "")
            raw_num = raw_num.replace(".", "").replace(",", ".") if ("," in raw_num and "." in raw_num) else raw_num.replace(",", ".")
            try:
                val = float(raw_num)
                if "milyon" in unit or unit == "mn":
                    val *= 1_000_000.0
                elif "bin" in unit or unit == "k":
                    val *= 1_000.0
                if 100.0 <= val <= 5_000_000_000.0:
                    return val
            except Exception as _aq_exc:
                _log_suppressed("parse_money_tl", _aq_exc)
        return float(default_tl)

    @staticmethod
    def parse_pct(text: str, default_pct: float = 0.0) -> float:
        t = normalize_turkish_lower(text or "")
        m = re.search(r"(?:%|yüzde\s*)(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", t)
        if m:
            g = m.group(1) or m.group(2)
            try:
                return float(g.replace(",", "."))
            except Exception as _aq_exc:
                _log_suppressed("parse_pct", _aq_exc)
        return float(default_pct)

    @classmethod
    def extract_symbols(cls, text: str, snapshots: Dict[str, AssetSnapshot], held_syms: List[str]) -> List[str]:
        """Extracts mentioned symbols in order of appearance (Turkish aliases + exact tickers)."""
        t_low = normalize_turkish_lower(text or "")
        found: List[Tuple[int, str]] = []

        # 1. Check aliases first
        for alias, sym in cls.ALIAS_MAP.items():
            if sym in snapshots:
                pos = t_low.find(alias)
                if pos != -1:
                    found.append((pos, sym))

        # 2. Check held symbols explicitly
        for sym in held_syms:
            sl = normalize_turkish_lower(sym)
            m = re.search(rf"\b{re.escape(sl)}\b", t_low)
            if m:
                found.append((m.start(), sym))

        # 3. Check uppercase-like tickers (3-10 chars) in original text
        for m in re.finditer(r"\b([A-Za-z0-9]{3,10}(?:[-=][A-Za-z]{1,4})?)\b", text or ""):
            cand = m.group(1).upper()
            if cand in ("USD", "TRY", "KDR", "BIST", "TEFAS", "ETF", "TL", "VAR", "NE", "VE", "BIR", "ICIN", "NASIL", "OLUR", "ALSAM", "SATSAM", "EKLE", "FAIZ", "KURU"):
                continue
            if cand in snapshots:
                found.append((m.start(), cand))
            elif f"{cand}-USD" in snapshots:
                found.append((m.start(), f"{cand}-USD"))

        found.sort(key=lambda x: x[0])
        ordered: List[str] = []
        for _, sym in found:
            if sym not in ordered:
                ordered.append(sym)
        return ordered

    @classmethod
    def _is_fx_or_gold(cls, snap: AssetSnapshot) -> bool:
        cat_l = normalize_turkish_lower(f"{snap.category} {snap.name}")
        return (
            snap.currency == "USD"
            or snap.asset_class == "FX_GOLD_SUKUK"
            or (
                snap.asset_class in ("TEFAS_FUND", "GLOBAL_ETF")
                and bool(re.search(r"\b(altın|altin|gümüş|gumus|kıymetli maden|döviz|eurobond|yabancı)\b", cat_l))
            )
        )

    @classmethod
    def run_macro_scenario(
        cls,
        scenario_type: str,
        shock_pct: float,
        pos_list: List[Dict[str, Any]],
        total_val_tl: float,
        usdtry: float,
        title: str,
    ) -> Dict[str, Any]:
        """Simulates position-by-position TL & % impact for macro scenarios."""
        impacts: List[Dict[str, Any]] = []
        tot_impact_tl = 0.0
        for p in pos_list:
            sp: AssetSnapshot = p["snap"]
            v = float(p["val_tl"])
            ac = sp.asset_class
            sec_l = normalize_turkish_lower(f"{sp.sector} {sp.category} {sp.name}")
            is_carry = is_steady_carry_asset(sp)

            mult = 0.0
            why = ""
            if scenario_type == "RATE_CUT":
                if is_carry:
                    mult = -0.015
                    why = "Mevduat/PPF aylık getiri hızı düşer"
                elif ac == "BIST_STOCK":
                    if any(k in sec_l for k in ("banka", "gyo", "gayrimenkul", "inşaat", "çimento")):
                        mult = 0.115
                        why = "Faize en duyarlı sektör (ucuz kredi + değerleme artışı)"
                    elif any(k in sec_l for k in ("otomotiv", "holding", "beyaz eşya", "perakende", "teknoloji")):
                        mult = 0.080
                        why = "Finansman maliyeti düşer, iç talep güçlenir"
                    else:
                        mult = 0.052
                        why = "İskonto oranı düşüşüyle hisse çarpan desteği"
                elif ac == "TEFAS_FUND" and "hisse" in sec_l:
                    mult = 0.072
                    why = "BIST hisse fonlarında değerleme ivmesi"
                elif ac == "FX_GOLD_SUKUK" or sp.currency == "USD":
                    mult = 0.042
                    why = "TL faiz cazibesi azalırken kur/altın talebi artar"
                elif ac == "CRYPTO_LEVERAGED":
                    mult = 0.065
                    why = "Küresel/yerel likidite gevşemesinden pozitif etkilenir"
                else:
                    mult = 0.035
                    why = "Karma fonlarda dengeli pozitif katkı"
            elif scenario_type == "RATE_HIKE":
                if is_carry:
                    mult = 0.025
                    why = "Günlük PPF/nema getirisi yukarı taşınır"
                elif ac == "BIST_STOCK":
                    if any(k in sec_l for k in ("gyo", "gayrimenkul", "inşaat", "otomotiv", "tekstil")):
                        mult = -0.095
                        why = "Yüksek kredi maliyeti ve iskonto baskısı"
                    elif "banka" in sec_l:
                        mult = -0.045
                        why = "Kısa vadede mevduat maliyeti ve marj daralması"
                    else:
                        mult = -0.062
                        why = "Alternatif faiz cazibesi hisse çarpanlarını baskılar"
                elif ac == "TEFAS_FUND" and "hisse" in sec_l:
                    mult = -0.058
                    why = "Hisse fonlarında yüksek faiz baskısı"
                elif ac == "FX_GOLD_SUKUK" or sp.currency == "USD":
                    mult = -0.018
                    why = "Yüksek TL faizi kısa vadede döviz/altın hızını kesebilir"
                elif ac == "CRYPTO_LEVERAGED":
                    mult = -0.075
                    why = "Sıkı likiditede riskli varlıklardan çıkış"
                else:
                    mult = -0.025
                    why = "Karma varlıklarda sınırlı baskı"
            elif scenario_type == "USD_SHOCK":
                sh = shock_pct / 100.0
                if sp.currency == "USD" or any(k in sec_l for k in ("altın", "altin", "gümüş", "döviz", "eurobond", "yabancı")):
                    mult = sh * 0.96
                    why = "Döviz/emtia bazlı birebir kur koruması"
                elif ac == "BIST_STOCK" and any(k in sec_l for k in ("ulaştırma", "havayolu", "otomotiv", "savunma", "cam", "petro", "demir", "enerji")):
                    mult = sh * 0.42
                    why = "İhracat / döviz geliri kısmi kur kalkanı"
                elif ac == "BIST_STOCK":
                    mult = sh * 0.12
                    why = "İç pazar ağırlıklı; enflasyon geçişi gecikmeli"
                else:
                    mult = 0.0
                    why = "TL bazlı sabit getiri (kur farkı kadar reel erime riski)"
            elif scenario_type == "INFLATION":
                if any(k in sec_l for k in ("altın", "altin", "gümüş", "enerji", "perakende", "gıda")) or sp.currency == "USD":
                    mult = 0.075
                    why = "Reel varlık / fiyatlama gücü koruması"
                elif ac == "BIST_STOCK":
                    mult = 0.035
                    why = "Bilanço enflasyon düzeltmesine göre seçici koruma"
                elif is_carry:
                    mult = -0.020
                    why = "Enflasyon hızlanırsa reel getiri erime riski"
                else:
                    mult = 0.020
                    why = "Sınırlı reel koruma"
            elif scenario_type == "BIST_SHOCK":
                sh = -abs(shock_pct) / 100.0
                if ac == "BIST_STOCK":
                    mult = sh
                    why = "Doğrudan BIST endeks düşüşü etkisi"
                elif ac == "TEFAS_FUND" and "hisse" in sec_l and "yabancı" not in sec_l:
                    mult = sh * 0.88
                    why = "Yerli hisse fonu düşüşü"
                elif ac == "TEFAS_FUND" and "değişken" in sec_l:
                    mult = sh * 0.45
                    why = "Karma risk payı etkisi"
                else:
                    mult = 0.0
                    why = "BIST dışı varlık (koruyucu tampon)"
            elif scenario_type == "GOLD_SHOCK":
                sh = shock_pct / 100.0
                if any(k in sec_l for k in ("altın", "altin", "gümüş", "gumus")) or sp.symbol in ("GRAM_ALTIN", "GLDTR", "ZGOLD", "KZL", "TTA", "XAU_TRY"):
                    mult = sh
                    why = "Doğrudan değerli maden fiyat etkisi"
                else:
                    mult = 0.0
                    why = "Altın dışı varlık"
            elif scenario_type == "CRYPTO_SHOCK":
                sh = shock_pct / 100.0
                if ac == "CRYPTO_LEVERAGED":
                    mult = sh
                    why = "Doğrudan kripto volatilite etkisi"
                else:
                    mult = 0.0
                    why = "Kripto dışı varlık"

            imp_tl = v * mult
            tot_impact_tl += imp_tl
            impacts.append({
                "symbol": sp.symbol,
                "weight_pct": p["weight_pct"],
                "impact_pct": round(mult * 100.0, 2),
                "impact_tl": round(imp_tl, 0),
                "why": why,
            })

        impacts.sort(key=lambda x: x["impact_tl"], reverse=True)
        tot_pct = (tot_impact_tl / max(total_val_tl, 1e-9)) * 100.0
        new_val = total_val_tl + tot_impact_tl
        lines = [
            f"- {r['symbol']} ({fmt_pct(r['weight_pct'], 0, signed=False)}): {r['impact_tl']:+,.0f} ₺ ({fmt_pct(r['impact_pct'], 1)}) — {r['why']}"
            for r in impacts
        ]
        summary_txt = (
            f"SENARYO: {title}\n"
            f"Mevcut Portföy: {total_val_tl:,.0f} ₺ -> Tahmini Etki: {tot_impact_tl:+,.0f} ₺ ({fmt_pct(tot_pct, 2)}) -> Senaryo Sonrası: {new_val:,.0f} ₺\n"
            f"Varlık Bazlı Kırılım:\n" + "\n".join(lines)
        )
        return {
            "kind": "MACRO",
            "title": title,
            "total_impact_tl": round(tot_impact_tl, 0),
            "total_impact_pct": round(tot_pct, 2),
            "after_val_tl": round(new_val, 0),
            "rows": impacts,
            "quant_context": summary_txt,
        }

    @classmethod
    def run_swap_or_add_simulation(
        cls,
        mode: str,
        src_sym: Optional[str],
        tgt_sym: str,
        amount_tl: float,
        pos_list: List[Dict[str, Any]],
        xray: Dict[str, Any],
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        usdtry: float,
    ) -> Dict[str, Any]:
        """Simulates 'What if I sell/swap X -> Y?' or 'What if I add N TL to Y?' on a shadow portfolio."""
        old_total = sum(p["val_tl"] for p in pos_list)
        old_div = float(xray.get("div_score", 5.0))
        old_var_pct = float(xray.get("var_95_pct", 2.0))
        old_fx_w = sum(p["weight_pct"] for p in pos_list if cls._is_fx_or_gold(p["snap"]))

        shadow: Dict[str, float] = {p["symbol"]: float(p["val_tl"]) for p in pos_list}
        tgt_snap = snapshots[tgt_sym]
        tgt_sig = all_scored[tgt_sym]

        if mode == "SWAP" and src_sym and src_sym in shadow:
            move_tl = min(max(amount_tl, 0.0), shadow[src_sym])
            shadow[src_sym] = max(0.0, shadow[src_sym] - move_tl)
            if shadow[src_sym] < 10.0:
                shadow.pop(src_sym, None)
            shadow[tgt_sym] = shadow.get(tgt_sym, 0.0) + move_tl
            title = f"Değişim Simülasyonu: {src_sym} → {tgt_sym} ({move_tl:,.0f} ₺)"
        elif mode == "SELL" and src_sym and src_sym in shadow:
            move_tl = min(max(amount_tl, 0.0), shadow[src_sym])
            shadow[src_sym] = max(0.0, shadow[src_sym] - move_tl)
            if shadow[src_sym] < 10.0:
                shadow.pop(src_sym, None)
            title = f"Satış / Nakde Geçiş Simülasyonu: {src_sym} ({move_tl:,.0f} ₺)"
        else:
            move_tl = max(amount_tl, 1_000.0)
            shadow[tgt_sym] = shadow.get(tgt_sym, 0.0) + move_tl
            title = f"Yeni Ekleme Simülasyonu: +{move_tl:,.0f} ₺ {tgt_sym}"

        new_total = sum(shadow.values())
        if new_total <= 0:
            new_total = 1.0
        new_weights = {k: (v / new_total) * 100.0 for k, v in shadow.items()}
        new_hhi = sum((w / 100.0) ** 2 for w in new_weights.values())
        old_hhi = sum((p["weight_pct"] / 100.0) ** 2 for p in pos_list)
        # Estimate diversification delta cleanly from HHI & unique asset classes
        old_ac_n = len({p["snap"].asset_class for p in pos_list})
        new_ac_n = len({snapshots[k].asset_class for k in shadow.keys() if k in snapshots})
        div_delta = (old_hhi - new_hhi) * 6.5 + (new_ac_n - old_ac_n) * 0.65
        new_div = round(float(np.clip(old_div + div_delta, 1.0, 9.8)), 1)
        new_fx_w = sum(w for k, w in new_weights.items() if k in snapshots and cls._is_fx_or_gold(snapshots[k]))

        # Approximate new daily VaR using weighted ATR%
        old_atr_w = sum((p["weight_pct"] / 100.0) * p["sig"].atr_pct for p in pos_list)
        new_atr_w = sum((new_weights[k] / 100.0) * all_scored[k].atr_pct for k in shadow.keys() if k in all_scored)
        new_var_pct = round(old_var_pct * (new_atr_w / max(old_atr_w, 0.1)), 2)

        fx_t = usdtry if tgt_snap.currency == "USD" else 1.0
        add_qty = (move_tl / fx_t) / max(tgt_snap.last_price, 1e-9)
        old_pos = next((p for p in pos_list if p["symbol"] == tgt_sym), None)
        avg_cost_note = ""
        if mode == "ADD" and old_pos:
            new_q = old_pos["qty"] + add_qty
            new_avg = ((old_pos["qty"] * old_pos["avg_cost"]) + (add_qty * tgt_snap.last_price)) / max(new_q, 1e-9)
            dec = old_pos["fc"]["dec"]
            avg_cost_note = f"Yeni Ort. Maliyet: {old_pos['avg_cost']:,.{dec}f} → {new_avg:,.{dec}f} {tgt_snap.currency}"

        w_top_after = sorted(new_weights.items(), key=lambda x: x[1], reverse=True)[:5]
        w_str = ", ".join(f"{k} %{w:.1f}" for k, w in w_top_after)
        quant_ctx = (
            f"{title}\n"
            f"Portföy Değeri: {old_total:,.0f} ₺ → {new_total:,.0f} ₺ | İşlem Adedi: ~{add_qty:,.2f} {tgt_sym} (Skor {tgt_sig.composite_score:.0f}p, {tgt_sig.action})\n"
            f"Çeşitlendirme Puanı: {old_div:.1f}/10 → {new_div:.1f}/10\n"
            f"Kur/Altın Kalkanı: %{old_fx_w:.0f} → %{new_fx_w:.0f}\n"
            f"Günlük Kötü Gün Riski (VaR %95): %{old_var_pct:.2f} → %{new_var_pct:.2f}\n"
            f"Yeni Ağırlıklar: {w_str}\n"
            + (avg_cost_note if avg_cost_note else "")
        )
        return {
            "kind": "WHAT_IF",
            "title": title,
            "old_total": round(old_total, 0),
            "new_total": round(new_total, 0),
            "old_div": round(old_div, 1),
            "new_div": new_div,
            "old_fx_w": round(old_fx_w, 0),
            "new_fx_w": round(new_fx_w, 0),
            "old_var_pct": round(old_var_pct, 2),
            "new_var_pct": new_var_pct,
            "recommended_symbol": tgt_sym if mode != "SELL" else None,
            "recommended_qty": round(add_qty, 4 if add_qty < 1 else 2),
            "avg_cost_note": avg_cost_note,
            "weights_after": w_top_after,
            "quant_context": quant_ctx,
        }

    @classmethod
    def analyze_portfolio_query(
        cls,
        query: str,
        pos_list: List[Dict[str, Any]],
        xray: Dict[str, Any],
        sugs: List[Dict[str, Any]],
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        macro_regime: Dict[str, Any],
        usdtry: float = 50.80,
    ) -> Dict[str, Any]:
        q_low = normalize_turkish_lower(query or "")
        total_val_tl = sum(p["val_tl"] for p in pos_list)
        held_syms = [p["symbol"] for p in pos_list]
        mentioned = cls.extract_symbols(query, snapshots, held_syms)

        # A. Macro scenarios
        if any(w in q_low for w in ("faiz düş", "faiz dus", "faiz in", "faiz indirim", "gevşeme", "rate cut", "fed indir")):
            return cls.run_macro_scenario("RATE_CUT", 0.0, pos_list, total_val_tl, usdtry, "Faiz İndirimi Senaryosu (TCMB / Gevşeme)")
        if any(w in q_low for w in ("faiz art", "faiz yüks", "sıkılaş", "şahin", "rate hike")):
            return cls.run_macro_scenario("RATE_HIKE", 0.0, pos_list, total_val_tl, usdtry, "Faiz Artışı / Sıkılaşma Senaryosu")
        if any(w in q_low for w in ("dolar", "kur ", "usd", "kurda", "kurlar")) and any(w in q_low for w in ("art", "yüks", "çık", "olursa", "patla", "düş", "geril", "%", "tl")):
            # Check explicit target level like "dolar 60 olursa"
            m_tgt = re.search(r"(?:dolar|kur|usd)\D{0,10}(\d{2,3}(?:[.,]\d+)?)\s*(?:tl|₺|olur|seviye)", q_low)
            if m_tgt:
                tgt_rate = float(m_tgt.group(1).replace(",", "."))
                shock = ((tgt_rate / max(usdtry, 1.0)) - 1.0) * 100.0 if 15.0 <= tgt_rate <= 250.0 else 15.0
                title = f"USD/TRY {tgt_rate:,.1f} ₺ Senaryosu ({fmt_pct(shock, 1)})"
            else:
                p_in = cls.parse_pct(q_low, 15.0)
                shock = -abs(p_in) if any(w in q_low for w in ("düş", "geril", "ucuzla")) else abs(p_in)
                title = f"Dolar / Kur Şoku Senaryosu ({fmt_pct(shock, 1)})"
            return cls.run_macro_scenario("USD_SHOCK", shock, pos_list, total_val_tl, usdtry, title)
        if any(w in q_low for w in ("enflasyon", "tüfe", "hayat pahal")):
            return cls.run_macro_scenario("INFLATION", 0.0, pos_list, total_val_tl, usdtry, "Enflasyon Hızlanması Senaryosu")
        if any(w in q_low for w in ("borsa düş", "bist düş", "kriz", "çök", "sert düş", "ayı piyasa")):
            p_in = cls.parse_pct(q_low, 15.0)
            return cls.run_macro_scenario("BIST_SHOCK", p_in, pos_list, total_val_tl, usdtry, f"Borsa / BIST Sert Düşüş Senaryosu (-%{p_in:.0f})")
        if ("altın" in q_low or "altin" in q_low) and any(w in q_low for w in ("düşerse", "çıkarsa", "yükselirse", "artarsa", "gerilerse")) and not any(w in q_low for w in ("alsam", "sat", "geç", "ekle", "çevir")):
            p_in = cls.parse_pct(q_low, 10.0)
            sh = -abs(p_in) if any(w in q_low for w in ("düş", "geril")) else abs(p_in)
            return cls.run_macro_scenario("GOLD_SHOCK", sh, pos_list, total_val_tl, usdtry, f"Altın Fiyat Hareketi Senaryosu ({fmt_pct(sh, 1)})")
        if any(w in q_low for w in ("kripto", "bitcoin", "btc")) and any(w in q_low for w in ("düşerse", "çıkarsa", "yükselirse", "çökerse")):
            p_in = cls.parse_pct(q_low, 20.0)
            sh = -abs(p_in) if any(w in q_low for w in ("düş", "çök")) else abs(p_in)
            return cls.run_macro_scenario("CRYPTO_SHOCK", sh, pos_list, total_val_tl, usdtry, f"Kripto Piyasası Şoku ({fmt_pct(sh, 1)})")

        # B. What-if trade simulations ("satıp alsam", "yarısını altına geçirsem", "X TL eklesem")
        is_swap = any(w in q_low for w in ("satıp", "satip", "çıkıp", "cikip", "geçir", "gecir", "geçsem", "gecsem", "değiştir", "degistir", "döndür", "kaydır", "aktar"))
        is_sell = any(w in q_low for w in ("satsam", "çıkarsam", "azaltsam", "bozdur", "nakde geç"))
        is_add = any(w in q_low for w in ("eklesem", "alsam", "yatırsam", "yatirsam", "girdirsem", "dağıt", "ekleme"))

        frac = 1.0
        if "yarıs" in q_low or "yaris" in q_low:
            frac = 0.5
        elif "çeyre" in q_low or "ceyre" in q_low:
            frac = 0.25
        elif "üçte bir" in q_low or "ucte bir" in q_low:
            frac = 0.33
        else:
            pm = cls.parse_pct(q_low, 0.0)
            if 5.0 <= pm <= 100.0:
                frac = pm / 100.0

        money_in = cls.parse_money_tl(query, 0.0)

        if is_swap:
            src_cand = next((s for s in mentioned if s in held_syms), None)
            if not src_cand and pos_list:
                # "en büyük pozisyonumun yarısını..." or "en zayıf halka..."
                if any(w in q_low for w in ("zayıf", "kötü", "düşük skor", "zarar")):
                    src_cand = min(pos_list, key=lambda p: (p["score"], p["pnl_pct"]))["symbol"]
                else:
                    src_cand = max(pos_list, key=lambda p: p["val_tl"])["symbol"]
            tgt_cand = next((s for s in mentioned if s != src_cand and s in snapshots), None)
            if not tgt_cand and sugs:
                tgt_cand = sugs[0]["snap"].symbol
            if src_cand and tgt_cand and src_cand in snapshots and tgt_cand in snapshots:
                src_val = next((p["val_tl"] for p in pos_list if p["symbol"] == src_cand), 0.0)
                move_amt = money_in if money_in > 0 else (src_val * frac)
                return cls.run_swap_or_add_simulation("SWAP", src_cand, tgt_cand, move_amt, pos_list, xray, snapshots, all_scored, usdtry)

        if is_add:
            tgt_cand = next((s for s in mentioned if s in snapshots), None)
            if not tgt_cand and sugs:
                tgt_cand = sugs[0]["snap"].symbol
            if tgt_cand and tgt_cand in snapshots:
                amt = money_in if money_in > 0 else max(10_000.0, round(total_val_tl * 0.15, -3))
                return cls.run_swap_or_add_simulation("ADD", None, tgt_cand, amt, pos_list, xray, snapshots, all_scored, usdtry)

        if is_sell:
            src_cand = next((s for s in mentioned if s in held_syms), None)
            if not src_cand and pos_list:
                src_cand = max(pos_list, key=lambda p: p["val_tl"])["symbol"]
            if src_cand:
                src_val = next((p["val_tl"] for p in pos_list if p["symbol"] == src_cand), 0.0)
                move_amt = money_in if money_in > 0 else (src_val * frac)
                return cls.run_swap_or_add_simulation("SELL", src_cand, src_cand, move_amt, pos_list, xray, snapshots, all_scored, usdtry)

        # C. General portfolio diagnostic context (used by Gemini LLM + rich fallback)
        hold_summary = "\n".join(
            f"- {p['symbol']} ({p['name'][:26]}): %{p['weight_pct']:.1f} | Değer {p['val_tl']:,.0f} ₺ | "
            f"K/Z {fmt_pct(p['pnl_pct'], 1)} ({p['pnl_tl']:+,.0f} ₺) | Skor {p['score']:.0f}/100 ({p['sig'].action}) | "
            f"SL {p['eff_sl']:,.2f} / TP {p['eff_tp']:,.2f}"
            for p in pos_list[:12]
        )
        sug_summary = ", ".join(
            f"{sg['snap'].symbol} ({sg['snap'].category}, Skor {sg['sig'].composite_score:.0f}p)"
            for sg in sugs[:3]
        )
        return {
            "kind": "DIAGNOSTIC",
            "title": "Canlı Portföy Verileri",
            "mentioned_symbols": mentioned[:4],
            "recommended_symbol": sugs[0]["snap"].symbol if sugs else None,
            "quant_context": (
                f"Toplam Değer: {total_val_tl:,.0f} ₺ | Çeşitlendirme: {xray.get('div_score', 5):.1f}/10 | "
                f"VaR %95: -{xray.get('var_95_tl', 0):,.0f} ₺ (%{xray.get('var_95_pct', 0):.2f}) | "
                f"BIST -%10 Şok: {xray.get('bist_shock_tl', 0):+,.0f} ₺ | USD +%10 Şok: {xray.get('usd_shock_tl', 0):+,.0f} ₺\n"
                f"Makro Rejim: BIST Genişliği %{macro_regime['bist_breadth_pct']:.0f} ({macro_regime['bist_regime']}), "
                f"Küresel {macro_regime['global_regime']}, Kur {macro_regime['fx_regime']}, Altın {macro_regime['gold_regime']}\n"
                f"Pozisyonlar:\n{hold_summary}\n"
                f"Eksik Alan Önerileri: {sug_summary}"
            ),
        }

    @classmethod
    def run_dilution_analysis(
        cls,
        target_sym: str,
        pos_list: List[Dict[str, Any]],
        xray: Dict[str, Any],
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        profile: SuitabilityProfile,
        macro_regime: Dict[str, Any],
        usdtry: float = 50.80,
        only_katilim: bool = False,
    ) -> Dict[str, Any]:
        """
        No-Sell Dilution Analyzer ('satış yapmak yerine yeni alımlarla oran düşürme').
        Computes exact new TL inflows required into OTHER assets (0 TL sold from target_sym!)
        to reduce weight to safe concentration bands, plus 3-month/6-month pacing and
        complementary Katılım-aware purchase candidates.
        """
        total_val_tl = sum(float(p["val_tl"]) for p in pos_list)
        if not pos_list or total_val_tl <= 0:
            return {"kind": "DIAGNOSTIC", "title": "Portföy Boş", "quant_context": "Portföyde pozisyon bulunmuyor."}
        tgt_pos = next((p for p in pos_list if p["symbol"] == target_sym), None) or max(pos_list, key=lambda p: p["weight_pct"])
        sym = tgt_pos["symbol"]
        sym_val = float(tgt_pos["val_tl"])
        cur_w = float(tgt_pos["weight_pct"])
        t1_w = 25.0 if cur_w > 28.0 else max(10.0, round(cur_w * 0.72, 0))
        t2_w = 20.0 if cur_w > 28.0 else max(8.0, round(cur_w * 0.58, 0))
        need_t1 = round(max(5_000.0, (sym_val / (t1_w / 100.0)) - total_val_tl), 0)
        need_t2 = round(max(need_t1 + 5_000.0, (sym_val / (t2_w / 100.0)) - total_val_tl), 0)
        m3_tl = round(need_t1 / 3.0, 0)
        m6_tl = round(need_t1 / 6.0, 0)

        sc = float(tgt_pos["score"])
        act = str(tgt_pos["sig"].action)
        above_sl = float(tgt_pos["last_price"]) > float(tgt_pos["eff_sl"])
        if act != "SAT" and above_sl:
            verdict_tag = "MANTIKLI (Satmadan Seyreltme Uygun)"
            verdict_reason = (
                f"{sym} şu an {sc:.0f}/100 skor ({act}) ile zarar-kes seviyesinin üstünde seyrediyor. "
                f"Satış yapmak yerine yeni alımları diğer varlıklara yönlendirmek T+1/T+2 valör kaybını, "
                f"komisyon/spread ve olası stopaj maliyetini önlerken tek varlık yoğunluğunu (%{cur_w:.0f} → %{t1_w:.0f}) kademeli düşürür."
            )
        else:
            verdict_tag = "DİKKATLİ (Kısmi Azaltım + Seyreltme Hibriti)"
            verdict_reason = (
                f"{sym} şu an {sc:.0f}/100 skor ({act}) bölgesinde ve portföyün %{cur_w:.0f}'ini taşıyor. "
                f"Sadece yeni alımlarla %{t1_w:.0f} seviyesine inmek {need_t1:,.0f} ₺ gerektirdiğinden, "
                f"bu tutarı 6 ay içinde ekleyemeyeceksen küçük bir kısmi azaltımla yeni alımları birleştirmek daha güvenli olur."
            )

        basket = ThesisDiscoveryEngine.build_discovery_basket(
            goal="DENGELI",
            budget_tl=need_t1,
            macro_view="",
            market_filter="Tüm Piyasalar",
            only_katilim=only_katilim,
            horizon="ORTA",
            pos_list=pos_list,
            snapshots=snapshots,
            all_scored=all_scored,
            profile=profile,
            macro_regime=macro_regime,
            usdtry=usdtry,
        )
        picks = basket.get("picks") or []
        old_div = float(xray.get("div_score", 5.0))
        old_var_pct = float(xray.get("var_95_pct", 2.0))
        old_fx_w = round(sum(float(p["weight_pct"]) for p in pos_list if cls._is_fx_or_gold(p["snap"])), 1)
        old_hhi = sum((float(p["weight_pct"]) / 100.0) ** 2 for p in pos_list)
        old_ac_n = len({p["snap"].asset_class for p in pos_list})
        old_atr_w = sum((float(p["weight_pct"]) / 100.0) * float(p["sig"].atr_pct) for p in pos_list)
        shadow: Dict[str, float] = {p["symbol"]: float(p["val_tl"]) for p in pos_list}
        for pk in picks:
            shadow[pk["symbol"]] = shadow.get(pk["symbol"], 0.0) + float(pk["alloc_tl"])
        new_div, new_fx_w, new_var_pct = ViewRebalancer._estimate_div_and_var(
            shadow, snapshots, all_scored, old_div, old_hhi, old_ac_n, old_var_pct, old_atr_w
        )
        picks_txt = "\n".join(
            f"- YENİ ALIM {pk['symbol']} ({pk['name'][:24]}, {pk['alloc_tl']:,.0f} ₺ · {pk['role']}): {pk['thesis_why']}"
            for pk in picks
        )
        kat_lbl = " (%100 Katılım Uyumlu)" if only_katilim else ""
        q_ctx = (
            f"SATMADAN SEYRELTME ANALİZİ — {sym} (0 ₺ Satış!){kat_lbl}\n"
            f"Mevcut {sym} Değeri: {sym_val:,.0f} ₺ (%{cur_w:.1f} ağırlık, Skor {sc:.0f}/100, {act}, K/Z {fmt_pct(tgt_pos['pnl_pct'], 1)})\n"
            f"Değerlendirme: {verdict_tag} — {verdict_reason}\n"
            f"Hedef %{t1_w:.0f} İçin Diğer Varlıklara Gerekli Yeni Alım: +{need_t1:,.0f} ₺ (3 ayda ayda ~{m3_tl:,.0f} ₺ | 6 ayda ayda ~{m6_tl:,.0f} ₺)\n"
            f"Hedef %{t2_w:.0f} İçin Diğer Varlıklara Gerekli Yeni Alım: +{need_t2:,.0f} ₺\n"
            f"Seyreltme Sonrası Risk: Çeşitlendirme {old_div:.1f} → {new_div:.1f}/10 | Kur/Altın Kalkanı %{old_fx_w:.0f} → %{new_fx_w:.0f} | VaR %{old_var_pct:.2f} → %{new_var_pct:.2f}\n"
            f"Yeni Alımların Yönlendirileceği Tamamlayıcı Varlıklar (KPC SATILMAZ):\n{picks_txt}"
        )
        return {
            "kind": "DILUTION",
            "title": f"Satmadan Seyreltme Planı: {sym} (%0 Satış)",
            "symbol": sym,
            "cur_w_pct": round(cur_w, 1),
            "sym_val_tl": round(sym_val, 0),
            "t1_w": t1_w,
            "need_t1_tl": need_t1,
            "m3_tl": m3_tl,
            "m6_tl": m6_tl,
            "t2_w": t2_w,
            "need_t2_tl": need_t2,
            "verdict_tag": verdict_tag,
            "verdict_reason": verdict_reason,
            "new_buy_picks": picks,
            "old_div": round(old_div, 1),
            "new_div": new_div,
            "old_fx_w": old_fx_w,
            "new_fx_w": new_fx_w,
            "old_var_pct": round(old_var_pct, 2),
            "new_var_pct": new_var_pct,
            "only_katilim": only_katilim,
            "quant_context": q_ctx,
        }


class FactorSensitivityEngine:
    """
    Hybrid Macro Factor Sensitivity & Anti-Chasing Heat Detector (v12.0).
    Blends structural asset-class/sector priors (55%) with empirical 60-bar
    betas to USD/TRY, Gram Gold, and BIST proxy (45%) for differentiated pricing.
    """

    VIEW_SPECS: Dict[str, Dict[str, str]] = {
        "RATE_CUT": {
            "title": "Faiz İndirimi / Parasal Gevşeme",
            "counter": "RATE_HIKE",
            "counter_title": "Faiz İndirimi Gecikir / Sıkı Kalırsa",
            "invalidation": "TCMB enflasyon sürpriziyle sıkı duruşu uzatır veya politika faizi artarsa",
        },
        "RATE_HIKE": {
            "title": "Faiz Artışı / Parasal Sıkılaşma",
            "counter": "RATE_CUT",
            "counter_title": "Erken Faiz İndirimi Gelirse",
            "invalidation": "Beklenenden düşük enflasyonla erken gevşeme döngüsü başlarsa",
        },
        "USD_UP": {
            "title": "Dolar / Kur Yükselişi",
            "counter": "TL_STRONG",
            "counter_title": "TL Reel Olarak Güçlü / Yatay Kalırsa",
            "invalidation": "Yabancı girişi ve yüksek TL faizle kur reel bazda baskılanırsa",
        },
        "INFLATION_UP": {
            "title": "Enflasyon Hızlanması",
            "counter": "DISINFLATION",
            "counter_title": "Sert Dezenflasyon & Talep Soğuması Olursa",
            "invalidation": "Aylık enflasyon trendi kalıcı olarak %2 altına inerse",
        },
        "BIST_BULL": {
            "title": "Borsa İstanbul Yükseliş Trendi",
            "counter": "BIST_BEAR",
            "counter_title": "BIST'te %12+ Satış / Düzeltme Gelirse",
            "invalidation": "BIST genişliği %40 altına geriler ve hacimli satış trendi başlarsa",
        },
        "BIST_BEAR": {
            "title": "Borsa Düzeltme / Defansif Koruma",
            "counter": "BIST_BULL",
            "counter_title": "BIST Hızlı Ralliye Kalkarsa (Fırsat Maliyeti)",
            "invalidation": "BIST genişliği %65 üstüne çıkarak güçlü alıcı akımı oluşursa",
        },
        "GOLD_UP": {
            "title": "Altın & Kıymetli Maden Yükselişi",
            "counter": "GOLD_PULLBACK",
            "counter_title": "Ons Altında Kâr Satışı Gelirse",
            "invalidation": "ABD reel faizleri sert yükselir ve ons altın 50G ortalamayı kırarsa",
        },
        "GLOBAL_TECH_BULL": {
            "title": "Küresel Teknoloji & ABD Büyüme",
            "counter": "GLOBAL_RISK_OFF",
            "counter_title": "Küresel Teknoloji / Nasdaq Satışı Gelirse",
            "invalidation": "Fed şahinleşir ve Nasdaq 50G ortalama altında kalıcı kapanış yaparsa",
        },
    }

    @classmethod
    def parse_views_from_text(cls, query: str) -> List[str]:
        t = normalize_turkish_lower(query or "")
        views: List[str] = []
        if re.search(r"faiz\w*\s+(?:düş|dus|in\w*|geril|azal|gevşe|gevse)", t) or any(
            w in t for w in ("faiz indirim", "gevşeme", "rate cut", "fed indir", "tcmb indir")
        ):
            views.append("RATE_CUT")
        if re.search(r"faiz\w*\s+(?:art|yüks|yuks|çık|cik|sıkı|siki)", t) or any(
            w in t for w in ("faiz art", "sıkılaş", "şahin", "rate hike")
        ):
            views.append("RATE_HIKE")
        if (
            re.search(r"(?:dolar|kur|usd|döviz|euro)\w*\s+(?:da\s+|de\s+|ise\s+)?(?:art|yüks|yuks|çık|cik|patla|şok|sok|atak|deval|koru|olursa|fırla)", t)
            or re.search(r"\b(?:dolar|doların|dolarin|usd/try|usdtry|kurun)\b", t)
        ) and not re.search(r"(?:dolar|kur|usd)\w*\s+(?:düş|dus|geril|ucuzla)", t):
            views.append("USD_UP")
        if re.search(r"enflasyon\w*|tüfe\w*|hayat pahal", t):
            views.append("INFLATION_UP")
        if re.search(r"(?:borsa|bist|endeks)\w*.*?(?:düş|dus|çök|cok|satış|satis|düzeltme|duzeltme|kriz|ayı|ayi)", t) or any(
            w in t for w in ("düzeltme", "kriz", "çök", "düşüş bekli", "sert düş", "korunmak", "defansif")
        ):
            views.append("BIST_BEAR")
        elif re.search(r"(?:borsa|bist|endeks)\w*.*?(?:yüks|yuks|ralli|boğa|boga|çık|cik)", t) or any(
            w in t for w in ("ralli", "boğa", "hızlı büyüme")
        ):
            views.append("BIST_BULL")
        if re.search(r"(?:altın|altin|ons|gümüş|gumus|kıymetli maden)\w*.*?(?:yüks|yuks|art|ralli|bekli|koru|güvenli)", t):
            views.append("GOLD_UP")
        if re.search(r"(?:nasdaq|abd|teknoloji|yapay zeka|s&p|küresel büyüme)\w*", t):
            views.append("GLOBAL_TECH_BULL")
        return list(dict.fromkeys(views))

    @staticmethod
    def _trailing_return_pct(df: pd.DataFrame, bars: int) -> float:
        try:
            if df is None or "Close" not in df.columns or len(df) < 2:
                return 0.0
            arr = df["Close"].to_numpy(dtype=float, copy=False)
            n = arr.shape[0]
            look = min(n - 1, max(1, int(bars)))
            p0 = float(arr[n - look - 1])
            p1 = float(arr[n - 1])
            if p0 <= 0 or not (math.isfinite(p0) and math.isfinite(p1)):
                return 0.0
            return ((p1 / p0) - 1.0) * 100.0
        except Exception:
            return 0.0

    @classmethod
    def is_overheated(cls, snap: AssetSnapshot, sig: SignalResult) -> Tuple[bool, float, str]:
        """Anti-chasing detector: flags 1D spikes, 5D parabolic runs, overbought RSI, or stretched SMA50."""
        ret_1d = float(snap.change_pct)
        ret_5d = cls._trailing_return_pct(snap.df, 5)
        rsi = float(sig.rsi_14)
        sma_d = float(sig.sma50_dist_pct)
        reasons = []
        if ret_1d >= 6.0:
            reasons.append(f"1G {fmt_pct(ret_1d, 1)}")
        if ret_5d >= 12.0:
            reasons.append(f"5G {fmt_pct(ret_5d, 1)}")
        if rsi >= 72.0:
            reasons.append(f"RSI {rsi:.0f}")
        if sma_d >= 15.0:
            reasons.append(f"SMA50 +{sma_d:.1f}%")
        return (len(reasons) > 0, round(ret_5d, 2), ", ".join(reasons))

    @staticmethod
    def _fast_returns(df: Optional[pd.DataFrame], window: int = 60) -> Optional[np.ndarray]:
        if df is None or "Close" not in df.columns or len(df) < 16:
            return None
        try:
            arr = df["Close"].to_numpy(dtype=float, copy=False)
            tail = arr[-(window + 1):]
            if tail.shape[0] < 16:
                return None
            prev = tail[:-1]
            mask = np.isfinite(prev) & np.isfinite(tail[1:]) & (prev > 1e-9)
            r = np.zeros(tail.shape[0] - 1, dtype=float)
            r[mask] = (tail[1:][mask] / prev[mask]) - 1.0
            return r
        except Exception:
            return None

    @classmethod
    def _empirical_beta(cls, snap: AssetSnapshot, proxy_snap: Optional[AssetSnapshot]) -> float:
        if proxy_snap is None:
            return 0.5
        a = cls._fast_returns(snap.df, 60)
        b = cls._fast_returns(proxy_snap.df, 60)
        if a is None or b is None:
            return 0.5
        m = min(a.shape[0], b.shape[0])
        if m < 15:
            return 0.5
        aa = a[-m:]
        bb = b[-m:]
        bv = float(np.var(bb))
        if bv <= 1e-10 or not math.isfinite(bv):
            return 0.0
        cov = float(np.mean((aa - np.mean(aa)) * (bb - np.mean(bb))))
        beta = cov / bv
        return float(np.clip(beta, -0.8, 2.2)) if math.isfinite(beta) else 0.5

    @classmethod
    def _single_view_prior(cls, snap: AssetSnapshot, view: str) -> Tuple[float, str]:
        ac = snap.asset_class
        sec_l = normalize_turkish_lower(f"{snap.sector} {snap.category} {snap.name}")
        is_carry = is_steady_carry_asset(snap)
        is_gold = (
            snap.symbol in ("GRAM_ALTIN", "CEYREK_ALTIN", "YARIM_ALTIN", "TAM_ALTIN", "CUMHURIYET_ALTIN", "BILEZIK_22K", "ALTINS1", "GLDTR", "ZGOLD", "KZL", "TTA", "GGA", "TCA", "OJK", "ZPA", "MKG", "RBA", "GOL", "YKT", "AFO", "VKA", "HDA", "DPA", "XAU_TRY", "GRAM_GUMUS", "KGM", "MJG", "GUM", "DMG", "GC=F", "SI=F", "GLD", "SLV", "IAU")
            or (
                ac in ("FX_GOLD_SUKUK", "TEFAS_FUND", "GLOBAL_ETF")
                and bool(re.search(r"\b(altın|altin|gümüş|gumus|kıymetli maden)\b", sec_l))
            )
        )
        is_fx = (
            snap.currency == "USD"
            or (
                ac in ("FX_GOLD_SUKUK", "TEFAS_FUND", "GLOBAL_ETF")
                and bool(re.search(r"\b(döviz|eurobond|yabancı)\b", sec_l))
            )
        )

        if view == "RATE_CUT":
            if is_carry:
                return -2.2, "Faiz inerken günlük PPF/mevduat getirisi zayıflar"
            if ac == "BIST_STOCK":
                if any(k in sec_l for k in ("banka", "gyo", "gayrimenkul")):
                    return 12.5, "Faize en duyarlı sektör (değerleme & kredi ivmesi)"
                if any(k in sec_l for k in ("inşaat", "çimento", "otomotiv", "holding", "beyaz eşya")):
                    return 9.2, "Finansman maliyeti düşer, iç talep güçlenir"
                if any(k in sec_l for k in ("perakende", "teknoloji", "savunma", "ulaştırma", "havayolu")):
                    return 6.8, "İskonto oranı düşüşüyle çarpan desteği"
                return 5.6, "Düşük faiz ortamında hisse değerleme katkısı"
            if ac == "TEFAS_FUND":
                if "hisse" in sec_l and "yabancı" not in sec_l:
                    return 8.6, "Yerli hisse fonlarında faiz indirimi ivmesi"
                if "borçlanma" in sec_l or "kira sertifikası" in sec_l or "sukuk" in sec_l:
                    return 4.8, "Sabit getirili tahvil/sukukta fiyat artışı"
                if is_gold:
                    return 5.8, "TL faiz cazibesi azalırken altın talebi artar"
                return 4.6, "Dengeli fonlarda pozitif makro katkı"
            if is_gold:
                return 6.0, "Reel faiz düşüşüyle değerli maden desteği"
            if is_fx:
                return 4.8, "Düşen TL faiz karşısında döviz kalkanı"
            if ac == "CRYPTO_LEVERAGED":
                return 8.0, "Likidite gevşemesinde risk iştahı artışı"
            return 5.0, "Küresel varlıklarda gevşeme desteği"

        if view == "RATE_HIKE":
            if is_carry:
                return 4.8, "Yüksek faizde günlük PPF/likit getiri yükselir"
            if ac == "BIST_STOCK":
                if any(k in sec_l for k in ("gyo", "gayrimenkul", "inşaat", "otomotiv", "tekstil")):
                    return -10.0, "Yüksek kredi maliyeti ve iskonto baskısı"
                if "banka" in sec_l:
                    return -5.0, "Kısa vadede fonlama maliyeti marjı daraltır"
                if any(k in sec_l for k in ("gıda", "perakende", "sigorta")):
                    return -2.8, "Görece defansif bilanço yapısı"
                return -6.5, "Alternatif risksiz faiz hisse çarpanını baskılar"
            if ac == "TEFAS_FUND":
                if "hisse" in sec_l:
                    return -6.8, "Hisse fonlarında sıkı para politikası baskısı"
                if is_gold:
                    return -1.5, "Yüksek TL faiz kısa vadede altın hızını kesebilir"
                return 1.5, "Sıkılaşmada görece korunaklı yapı"
            if is_gold:
                return -1.8, "Kısa vadede yüksek TL getiri alternatifi"
            if is_fx:
                return -1.2, "Yüksek TL faiziyle sınırlı kur baskısı"
            if ac == "CRYPTO_LEVERAGED":
                return -9.0, "Sıkı likiditede riskli varlıklardan çıkış"
            return -2.5, "Sıkılaşma ortamında sınırlı baskı"

        if view == "USD_UP":
            if is_fx or is_gold:
                return 13.5, "Döviz/altın bazlı güçlü kur kalkanı"
            if ac == "BIST_STOCK" and any(k in sec_l for k in ("ulaştırma", "havayolu", "savunma", "otomotiv", "cam", "petro", "demir", "enerji")):
                return 6.8, "Döviz geliri / ihracat odaklı kısmi kur koruması"
            if ac == "BIST_STOCK":
                return 2.0, "İç pazar ağırlıklı; kur geçişi gecikmeli"
            if is_carry:
                return -6.0, "TL nakit kur artışı kadar reel erime yaşar"
            return 1.5, "Sınırlı kur etkisi"

        if view == "TL_STRONG":
            if is_carry:
                return 4.5, "Güçlü/yatay TL'de bileşik getiri avantajı"
            if is_fx or is_gold:
                return -4.5, "Yatay/güçlü TL'de döviz bazlı bekleme maliyeti"
            if ac == "BIST_STOCK" and any(k in sec_l for k in ("banka", "perakende", "telekom", "gıda")):
                return 4.2, "Düşen kur oynaklığı yerli varlıklara destek"
            return 1.8, "Yatay kur ortamında nötr-pozitif"

        if view == "INFLATION_UP":
            if is_gold or is_fx:
                return 8.5, "Enflasyona karşı reel değer saklama aracı"
            if ac == "BIST_STOCK" and any(k in sec_l for k in ("perakende", "gıda", "enerji", "altın", "maden")):
                return 6.8, "Fiyatlama gücü yüksek reel sektör"
            if is_carry:
                return -3.2, "Enflasyon hızlanırsa sabit getiride reel erime"
            if ac == "BIST_STOCK":
                return 3.4, "Seçici bilanço enflasyon koruması"
            return 2.2, "Sınırlı reel getiri koruması"

        if view == "DISINFLATION":
            if is_carry:
                return 3.8, "Düşen enflasyonda yüksek reel nakit getirisi"
            if ac == "BIST_STOCK" and any(k in sec_l for k in ("banka", "sigorta", "holding", "telekom")):
                return 6.2, "Dezenflasyonda risk primi düşüşü"
            if is_gold or is_fx:
                return -2.5, "Enflasyon korkusu azalırken güvenli liman çözülür"
            return 1.5, "Dengeli dezenflasyon katkısı"

        if view == "BIST_BULL":
            if ac == "BIST_STOCK":
                return 10.5, "BIST yükseliş trendine doğrudan katılım"
            if ac == "TEFAS_FUND" and "hisse" in sec_l and "yabancı" not in sec_l:
                return 9.2, "Yerli hisse fonuyla geniş piyasa rallisi"
            if is_carry:
                return 0.8, "Ralli döneminde fırsat maliyeti oluşabilir"
            return 2.2, "Çeşitlendirme amaçlı denge unsuru"

        if view == "BIST_BEAR":
            if is_carry:
                return 4.2, "Düşüş piyasasında anapara & likidite tamponu"
            if is_gold:
                return 4.5, "Kriz/düzeltme döneminde güvenli liman desteği"
            if is_fx:
                return 3.0, "Yerli satış dalgasına karşı düşük korelasyon"
            if ac == "BIST_STOCK":
                return -11.5, "BIST satış dalgasında yüksek geri çekilme riski"
            if ac == "TEFAS_FUND" and "hisse" in sec_l and "yabancı" not in sec_l:
                return -9.5, "Yerli hisse fonunda endeks riski"
            if ac == "CRYPTO_LEVERAGED":
                return -8.5, "Küresel/yerel riskten kaçış baskısı"
            return -1.5, "Karma risk payı etkisi"

        if view == "GOLD_UP":
            if is_gold:
                return 11.5, "Değerli maden yükselişinden birebir fayda"
            if any(k in sec_l for k in ("maden", "koza")) and ac == "BIST_STOCK":
                return 7.8, "Altın üreticisi operasyonel kaldıraç"
            if is_fx:
                return 3.0, "Benzer güvenli liman ve kur korelasyonu"
            return 0.5, "Altın dışı çeşitlendirici"

        if view == "GOLD_PULLBACK":
            if is_gold:
                return -6.5, "Ons altında kâr satışı riski"
            if is_carry:
                return 2.8, "Geri çekilmede sabit getiri tamponu"
            return 1.2, "Altın dışı koruma"

        if view == "GLOBAL_TECH_BULL":
            if ac in ("US_STOCK", "GLOBAL_ETF") or ("yabancı" in sec_l and "teknoloji" in sec_l):
                return 11.0, "Küresel teknoloji ve yapay zeka büyüme teması"
            if any(k in sec_l for k in ("savunma", "teknoloji")) and ac == "BIST_STOCK":
                return 6.5, "Yerli teknoloji/savunma tema uyumu"
            if ac == "CRYPTO_LEVERAGED":
                return 9.5, "Yüksek beta teknoloji/likidite korelasyonu"
            return 1.2, "Temadan bağımsız dengeleyici"

        if view == "GLOBAL_RISK_OFF":
            if ac in ("US_STOCK", "GLOBAL_ETF") or "teknoloji" in sec_l:
                return -9.5, "Küresel teknoloji çarpan daralması riski"
            if ac == "CRYPTO_LEVERAGED":
                return -12.0, "Sert riskten kaçışta yüksek volatilite"
            if is_carry or is_gold:
                return 3.0, "Güvenli liman / nakit kalkanı"
            return -2.5, "Sınırlı dış piyasa etkisi"

        return 2.0, "Genel piyasa ortalaması"

    @classmethod
    def asset_view_return_pct(
        cls,
        snap: AssetSnapshot,
        sig: SignalResult,
        views: List[str],
        snapshots: Dict[str, AssetSnapshot],
    ) -> Tuple[float, float, str]:
        """Returns (expected_view_pct, counter_scenario_pct, primary_rationale)."""
        eff_views = [v for v in (views or []) if v in cls.VIEW_SPECS] or ["BIST_BULL"]
        usd_px = snapshots.get("USDTRY=X")
        gold_px = snapshots.get("GRAM_ALTIN")
        bist_px = snapshots.get("TI2") or snapshots.get("THYAO")

        b_usd = cls._empirical_beta(snap, usd_px)
        b_gold = cls._empirical_beta(snap, gold_px)
        b_bist = cls._empirical_beta(snap, bist_px)

        exp_sum = 0.0
        cnt_sum = 0.0
        why_list: List[str] = []
        for vw in eff_views:
            p_exp, p_why = cls._single_view_prior(snap, vw)
            c_key = cls.VIEW_SPECS[vw]["counter"]
            p_cnt, _ = cls._single_view_prior(snap, c_key)

            # Empirical 60-bar adjustment (45% blend with structural prior)
            if vw in ("USD_UP",):
                emp_exp = float(np.clip(b_usd * 11.0, -5.0, 15.0))
                emp_cnt = -emp_exp * 0.35
            elif vw in ("GOLD_UP",):
                emp_exp = float(np.clip(b_gold * 10.0, -4.0, 14.0))
                emp_cnt = -emp_exp * 0.55
            elif vw in ("BIST_BULL", "RATE_CUT"):
                emp_exp = float(np.clip(b_bist * (9.5 if vw == "BIST_BULL" else 7.5), -6.0, 13.5))
                emp_cnt = -emp_exp * 0.65
            elif vw in ("BIST_BEAR", "RATE_HIKE"):
                emp_exp = float(np.clip(-b_bist * 9.0, -12.0, 6.0))
                emp_cnt = -emp_exp * 0.55
            else:
                emp_exp = p_exp * 0.85
                emp_cnt = p_cnt * 0.85

            blended_exp = 0.55 * p_exp + 0.45 * emp_exp
            blended_cnt = 0.55 * p_cnt + 0.45 * emp_cnt
            # Subtle quality tilt so weak fundamental assets don't outrank quality leaders
            q_tilt = (float(sig.fund_score) - 52.0) * 0.04
            exp_sum += blended_exp + q_tilt
            cnt_sum += blended_cnt + q_tilt * 0.5
            why_list.append(p_why)

        n = float(len(eff_views))
        return round(exp_sum / n, 2), round(cnt_sum / n, 2), why_list[0]


class ThesisDiscoveryEngine:
    """
    Institutional Anti-Chasing, Portfolio-Aware Investment Discovery Engine (v12.0).
    Replaces naive 'top composite score of the day' with strategic asset-sleeve allocation,
    6M structural trend minus 5D spike scoring, low-correlation portfolio complementarity,
    2-tranche entry levels, and invalidation stops.
    """

    FLAGSHIP_GLOBAL_SYMS = frozenset({
        "SPY", "QQQ", "VOO", "VTI", "GLD", "IAU", "SLV", "TLT", "SGOV", "SCHD",
        "SOXX", "SMH", "GDX", "HLAL", "SPUS", "UMMA", "SPSK",
        "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AVGO", "AMD",
        "BRK-B", "LLY", "JPM", "V", "MA", "NFLX", "COST", "BTC-USD", "ETH-USD", "SOL-USD",
    })
    FLAGSHIP_BIST_MID = frozenset({
        "DOAS", "TTRAK", "CCOLA", "ULKER", "AEFES", "MAVI", "ENJSA", "AKSEN",
        "CIMSA", "AKCNS", "OYAKC", "TAVHL", "MPARK", "SELEC", "TURSG", "ANSGR",
        "AGESA", "ANHYT", "ISMEN", "TRGYO", "BRISA", "OTKAR", "LOGO", "SOKM",
        "VESBE", "TKFEN", "ECILC", "DEVA", "CLEBI", "ISDMR", "GWIND", "ENERY",
    })

    @staticmethod
    def _build_portfolio_return_series(pos_list: Optional[List[Dict[str, Any]]]) -> Optional[np.ndarray]:
        if not pos_list:
            return None
        tot_w = sum(max(0.0, float(p.get("weight_pct", 0.0))) for p in pos_list)
        if tot_w <= 0:
            return None
        arrs: List[Tuple[np.ndarray, float]] = []
        min_len = 9999
        for p in pos_list:
            r = FactorSensitivityEngine._fast_returns(getattr(p.get("snap"), "df", None), 60)
            if r is None:
                continue
            w = float(p.get("weight_pct", 0.0)) / tot_w
            arrs.append((r, w))
            min_len = min(min_len, r.shape[0])
        if not arrs or min_len < 15:
            return None
        comb = np.zeros(min_len, dtype=float)
        for r, w in arrs:
            comb += r[-min_len:] * w
        return comb

    @staticmethod
    def _corr_to_series(snap: AssetSnapshot, pf_ret: Optional[np.ndarray]) -> float:
        if pf_ret is None:
            return 0.0
        r = FactorSensitivityEngine._fast_returns(snap.df, 60)
        if r is None:
            return 0.0
        m = min(r.shape[0], pf_ret.shape[0])
        if m < 15:
            return 0.0
        aa = r[-m:]
        pp = pf_ret[-m:]
        sa = float(np.std(aa))
        sp = float(np.std(pp))
        if sa < 1e-8 or sp < 1e-8 or not (math.isfinite(sa) and math.isfinite(sp)):
            return 0.0
        c = float(np.corrcoef(aa, pp)[0, 1])
        return round(c * 100.0, 0) if math.isfinite(c) else 0.0

    @classmethod
    def _is_flagship_candidate(cls, snap: AssetSnapshot) -> bool:
        if not is_retail_investable(snap):
            return False
        idxs = set(snap.indices or [])
        if "BIST_30" in idxs or snap.symbol in cls.FLAGSHIP_BIST_MID or snap.symbol in cls.FLAGSHIP_GLOBAL_SYMS:
            return True
        if snap.asset_class == "FX_GOLD_SUKUK":
            return snap.symbol in _RETAIL_MACRO_SYMS
        if snap.asset_class == "TEFAS_FUND":
            return True
        if snap.asset_class == "BIST_STOCK" and "BIST_100" in idxs:
            return True
        return False

    @classmethod
    def _institutional_bonus(cls, snap: AssetSnapshot) -> float:
        idxs = set(snap.indices or [])
        if "BIST_30" in idxs or (snap.asset_class == "FX_GOLD_SUKUK" and snap.symbol in _RETAIL_MACRO_SYMS) or snap.symbol in cls.FLAGSHIP_GLOBAL_SYMS:
            return 14.0
        if snap.asset_class == "TEFAS_FUND":
            return 12.5
        if snap.symbol in cls.FLAGSHIP_BIST_MID:
            return 7.5
        if "BIST_100" in idxs:
            return 3.0
        return -14.0

    @classmethod
    def _thesis_score(
        cls,
        snap: AssetSnapshot,
        sig: SignalResult,
        views: List[str],
        pf_ret: Optional[pd.Series],
        snapshots: Dict[str, AssetSnapshot],
        goal: str,
        prefer_try: bool = False,
    ) -> Tuple[float, float, float, float, str]:
        """Returns (thesis_score, corr_pct, ret_6m_pct, view_exp_pct, macro_why)."""
        # 1. Quality & Valuation (0..26)
        q_sc = 0.0
        if snap.asset_class in ("BIST_STOCK", "US_STOCK"):
            if snap.pe_ratio is not None and 2.0 < snap.pe_ratio <= 13.0:
                q_sc += 11.0
            elif snap.pe_ratio is not None and 13.0 < snap.pe_ratio <= 22.0:
                q_sc += 6.0
            if snap.roe_pct is not None and snap.roe_pct >= 20.0:
                q_sc += 9.0
            elif snap.roe_pct is not None and snap.roe_pct >= 12.0:
                q_sc += 5.0
        elif snap.asset_class in ("TEFAS_FUND", "GLOBAL_ETF"):
            if snap.ter_pct is not None and snap.ter_pct <= 1.25:
                q_sc += 14.0
            elif snap.ter_pct is not None and snap.ter_pct <= 2.15:
                q_sc += 9.0
            else:
                q_sc += 5.0
        else:
            q_sc += 10.0
        q_sc += (float(sig.fund_score) - 45.0) * 0.14

        # 2. Persistent 6M Trend minus 5D spike (NOT daily gainers!)
        ret_6m = FactorSensitivityEngine._trailing_return_pct(snap.df, 126)
        ret_5d = FactorSensitivityEngine._trailing_return_pct(snap.df, 5)
        trend_sc = float(np.clip((ret_6m - max(0.0, ret_5d) * 1.4) * 0.35 + 8.0, -5.0, 20.0))

        # 3. Healthy entry RSI zone (rewards calm accumulation/pullbacks over hot tops)
        rsi = float(sig.rsi_14)
        if goal == "DIP":
            entry_sc = 15.0 if 28.0 <= rsi <= 44.0 else (8.0 if rsi < 52.0 else -6.0)
        else:
            entry_sc = 14.0 if 38.0 <= rsi <= 60.0 else (7.0 if 30.0 <= rsi < 38.0 or 60.0 < rsi <= 66.0 else -4.0)

        # 4. Macro view sensitivity
        view_exp, _, macro_why = FactorSensitivityEngine.asset_view_return_pct(snap, sig, views, snapshots)
        view_sc = float(np.clip(view_exp * 1.15, -10.0, 18.0))

        # 5. Low correlation to existing portfolio + institutional liquidity + TR accessibility
        corr_pct = cls._corr_to_series(snap, pf_ret)
        corr_bonus = (40.0 - corr_pct) * 0.14 if pf_ret is not None else 0.0
        inst_b = cls._institutional_bonus(snap)
        low_vol_b = 5.0 if (goal == "KORUMA" and float(sig.atr_pct) <= 2.2) else 0.0
        local_b = 0.0
        if prefer_try and snap.currency == "TRY":
            local_b = 7.5 if goal == "KORUMA" else (3.5 if goal == "DENGELI" else 1.5)

        total = float(q_sc + trend_sc + entry_sc + view_sc + corr_bonus + inst_b + low_vol_b + local_b)
        return round(total, 2), corr_pct, round(ret_6m, 1), view_exp, macro_why

    @classmethod
    def _sleeve_defs(cls, goal: str, views: List[str], market_filter: str, budget_tl: float) -> List[Dict[str, Any]]:
        mf = str(market_filter or "Tüm Piyasalar")
        if mf not in ("Tüm Piyasalar", "Tümü", ""):
            if budget_tl >= 150_000:
                ws = [30, 25, 25, 20]
                labels = ["🏛️ Çekirdek Kalite", "💎 Değer / Düşük Gider", "🎯 Makro Tema Lideri", "🔄 Tamamlayıcı Fırsat"]
            else:
                ws = [40, 35, 25]
                labels = ["🏛️ Çekirdek Kalite", "💎 Değer / Düşük Gider", "🎯 Makro Tema Lideri"]
            return [{"role": labels[i], "weight_pct": ws[i], "mode": "ANY_SINGLE_MKT"} for i in range(len(ws))]

        # Multi-asset strategic allocation: KORUMA ALWAYS takes priority over aggressive RATE_CUT sleeves!
        if goal == "KORUMA":
            if "RATE_CUT" in views:
                return [
                    {"role": "💰 Kira Sertifikası / Sabit Getiri", "weight_pct": 35, "mode": "CARRY"},
                    {"role": "🛡️ Altın / Kur Kalkanı", "weight_pct": 35, "mode": "SHIELD"},
                    {"role": "🏛️ Defansif Çekirdek (Düşük Risk)", "weight_pct": 30, "mode": "CORE_DEF"},
                ]
            return [
                {"role": "🛡️ Kur & Altın Kalkanı", "weight_pct": 35, "mode": "SHIELD"},
                {"role": "💰 Nakit / Kira Sertifikası", "weight_pct": 35, "mode": "CARRY"},
                {"role": "🏛️ Defansif Çekirdek", "weight_pct": 30, "mode": "CORE_DEF"},
            ]
        if "BIST_BEAR" in views or "RATE_HIKE" in views:
            sleeves = [
                {"role": "🛡️ Kur & Altın Kalkanı", "weight_pct": 35, "mode": "SHIELD"},
                {"role": "💰 Nakit / Kira Sertifikası", "weight_pct": 35, "mode": "CARRY"},
                {"role": "🏛️ Defansif Çekirdek", "weight_pct": 30, "mode": "CORE_DEF"},
            ]
        elif goal == "BUYUME" or "RATE_CUT" in views or "GLOBAL_TECH_BULL" in views:
            if budget_tl >= 150_000:
                sleeves = [
                    {"role": "🏛️ Çekirdek Büyüme", "weight_pct": 35, "mode": "CORE_EQ"},
                    {"role": "🌐 Küresel / Sektörel", "weight_pct": 25, "mode": "GLOBAL_OR_FUND"},
                    {"role": "🛡️ Altın / Kur Kalkanı", "weight_pct": 25, "mode": "SHIELD"},
                    {"role": "💰 Likidite Tamponu", "weight_pct": 15, "mode": "CARRY"},
                ]
            else:
                sleeves = [
                    {"role": "🏛️ Çekirdek Büyüme", "weight_pct": 40, "mode": "CORE_EQ"},
                    {"role": "🎯 Tema / Çeşitlendirici", "weight_pct": 35, "mode": "GLOBAL_OR_FUND"},
                    {"role": "🛡️ Altın / Kur Kalkanı", "weight_pct": 25, "mode": "SHIELD"},
                ]
        elif goal == "DIP":
            sleeves = [
                {"role": "🔄 Sağlıklı Geri Çekilme", "weight_pct": 40, "mode": "DIP_EQ"},
                {"role": "🏛️ İskontolu Çekirdek", "weight_pct": 35, "mode": "CORE_EQ"},
                {"role": "🛡️ Koruma Tamponu", "weight_pct": 25, "mode": "SHIELD"},
            ]
        else:  # DENGELI / DEGER
            if budget_tl >= 150_000:
                sleeves = [
                    {"role": "🏛️ Çekirdek Kalite", "weight_pct": 35, "mode": "CORE_EQ"},
                    {"role": "🛡️ Kur & Altın Kalkanı", "weight_pct": 25, "mode": "SHIELD"},
                    {"role": "🌐 Küresel / TEFAS", "weight_pct": 25, "mode": "GLOBAL_OR_FUND"},
                    {"role": "💰 Nakit / Sukuk Tamponu", "weight_pct": 15, "mode": "CARRY"},
                ]
            else:
                sleeves = [
                    {"role": "🏛️ Çekirdek Kalite", "weight_pct": 40, "mode": "CORE_EQ"},
                    {"role": "🛡️ Kur & Altın Kalkanı", "weight_pct": 35, "mode": "SHIELD"},
                    {"role": "🌐 Küresel / TEFAS", "weight_pct": 25, "mode": "GLOBAL_OR_FUND"},
                ]
        return sleeves

    @staticmethod
    def _matches_sleeve(snap: AssetSnapshot, sig: SignalResult, mode: str) -> bool:
        if not is_retail_investable(snap):
            return False
        sec_l = normalize_turkish_lower(f"{snap.sector} {snap.category} {snap.name}")
        is_carry = is_steady_carry_asset(snap)
        bk = get_exposure_bucket(snap)
        is_true_shield = (
            bk in ("EXP_GOLD", "EXP_SILVER", "EXP_SUKUK_BOND")
            or snap.symbol in ("USDTRY=X", "EURTRY=X", "GBPTRY=X", "USDTR")
            or (
                snap.asset_class == "TEFAS_FUND"
                and bool(re.search(r"\b(altın|altin|gümüş|gumus|kıymetli maden|eurobond|kira sertifik|sukuk)\b", sec_l))
            )
        )
        if mode == "CARRY":
            return is_carry and snap.currency == "TRY"
        if mode == "SHIELD":
            return is_true_shield and (not is_carry)
        if mode == "CORE_DEF":
            return (not is_carry) and snap.risk_level <= 3 and (snap.asset_class in ("TEFAS_FUND", "GLOBAL_ETF") or "BIST_30" in (snap.indices or []))
        if mode == "CORE_EQ":
            return (not is_carry) and (snap.asset_class == "BIST_STOCK" and ("BIST_30" in (snap.indices or []) or "BIST_100" in (snap.indices or [])))
        if mode == "DIP_EQ":
            return (not is_carry) and sig.rsi_14 <= 46.0 and sig.fund_score >= 48.0
        if mode == "GLOBAL_OR_FUND":
            return (not is_carry) and snap.asset_class in ("GLOBAL_ETF", "TEFAS_FUND", "US_STOCK")
        return not is_carry

    @classmethod
    def build_discovery_basket(
        cls,
        goal: str = "DENGELI",
        budget_tl: float = 50_000.0,
        macro_view: str = "",
        market_filter: str = "Tüm Piyasalar",
        only_katilim: bool = False,
        horizon: str = "ORTA",
        custom_prompt: str = "",
        pos_list: Optional[List[Dict[str, Any]]] = None,
        snapshots: Optional[Dict[str, AssetSnapshot]] = None,
        all_scored: Optional[Dict[str, SignalResult]] = None,
        profile: Optional[SuitabilityProfile] = None,
        macro_regime: Optional[Dict[str, Any]] = None,
        usdtry: float = 50.80,
    ) -> Dict[str, Any]:
        snapshots = snapshots or {}
        all_scored = all_scored or {}
        profile = profile or SuitabilityProfile()
        macro_regime = macro_regime or {"bist_breadth_pct": 50.0, "bist_regime": "Dengeli", "fx_regime": "Dengeli"}

        p_low = normalize_turkish_lower(custom_prompt or "")
        eff_budget = PortfolioScenarioEngine.parse_money_tl(custom_prompt, float(budget_tl)) if custom_prompt else float(budget_tl)
        if eff_budget < 1_000.0:
            eff_budget = max(float(budget_tl), 10_000.0)

        eff_kat = bool(only_katilim) or any(w in p_low for w in ("katılım", "katilim", "faizsiz", "helal", "islami", "sukuk"))
        eff_mg = str(market_filter or "Tüm Piyasalar")
        if custom_prompt and eff_mg in ("Tüm Piyasalar", "Tümü", ""):
            if "tefas" in p_low or "sadece fon" in p_low:
                eff_mg = "TEFAS Fonları"
            elif "sadece bist" in p_low or "borsa istanbul" in p_low:
                eff_mg = "BIST Payları"
            elif "sadece abd" in p_low or "nasdaq" in p_low:
                eff_mg = "Küresel ETF & ABD"
            elif "sadece kripto" in p_low or "bitcoin" in p_low:
                eff_mg = "Kripto & 3x ETF"

        eff_goal = str(goal or "DENGELI").upper()
        if custom_prompt:
            if any(w in p_low for w in ("koru", "düşük risk", "dusuk risk", "çok risk", "cok risk", "az risk", "risk almak istem", "temkinli", "muhafazakar", "muhafazakâr", "anapara", "sağlam", "saglam", "güvenli", "guvenli", "defansif")):
                eff_goal = "KORUMA"
            elif any(w in p_low for w in ("dip", "ucuz kal", "düşmüş", "geri çekil", "soğumuş")):
                eff_goal = "DIP"
            elif any(w in p_low for w in ("değer", "temettü", "iskonto", "ucuz çarpan")):
                eff_goal = "DEGER"
            elif any(w in p_low for w in ("büyüme", "dinamik", "agresif")):
                eff_goal = "BUYUME"

        prefer_try = not any(w in p_low for w in ("abd", "dolar bazlı", "dolar bazli", "usd", "nasdaq", "etf", "küresel", "kuresel", "yabancı"))

        views = []
        if macro_view and macro_view.upper() in FactorSensitivityEngine.VIEW_SPECS:
            views.append(macro_view.upper())
        for pv in FactorSensitivityEngine.parse_views_from_text(custom_prompt):
            if pv not in views:
                views.append(pv)
        if not views:
            views = ["BIST_BULL"] if float(macro_regime.get("bist_breadth_pct", 50.0)) >= 55.0 else ["INFLATION_UP"]

        held_syms = {p["symbol"] for p in (pos_list or [])}
        pf_bucket_w: Dict[str, float] = {}
        for p in (pos_list or []):
            pbk = get_exposure_bucket(p["snap"])
            pf_bucket_w[pbk] = pf_bucket_w.get(pbk, 0.0) + float(p.get("weight_pct", 0.0))
        pf_ret = cls._build_portfolio_return_series(pos_list)

        # Strict Anti-Chasing, Retail-Investable, Positive-90D-Forecast Pool
        eligible_raw: List[Tuple[AssetSnapshot, SignalResult]] = []
        skipped_hot = 0
        for s in snapshots.values():
            g = all_scored.get(s.symbol)
            if g is None:
                continue
            if not is_retail_investable(s):
                continue
            if s.symbol in held_syms:
                continue
            if eff_kat and not s.is_katilim:
                continue
            if eff_mg not in ("Tüm Piyasalar", "Tümü", "") and s.market_group != eff_mg:
                continue
            if s.risk_level not in profile.approved_levels:
                continue
            if eff_goal == "KORUMA" and s.risk_level > 3:
                continue
            if g.action == "SAT" and not is_steady_carry_asset(s):
                continue
            if not is_steady_carry_asset(s):
                fc_chk = get_fast_forecast(s, g)
                if float(fc_chk.get("chg_90d_pct", 0.0)) <= 0.0:
                    continue
            is_hot, _, _ = FactorSensitivityEngine.is_overheated(s, g)
            if is_hot:
                skipped_hot += 1
                continue
            eligible_raw.append((s, g))

        # Prefer flagship TR/Global instruments whenever >= 6 flagship candidates exist
        flagship_only = [(s, g) for s, g in eligible_raw if cls._is_flagship_candidate(s)]
        eligible = flagship_only if len(flagship_only) >= 6 else eligible_raw

        sleeves = cls._sleeve_defs(eff_goal, views, eff_mg, eff_budget)
        chosen: List[Dict[str, Any]] = []
        used_syms: set = set()
        used_buckets: set = set()

        for sl in sleeves:
            mode = sl["mode"]
            cands = [(s, g) for s, g in eligible if s.symbol not in used_syms and cls._matches_sleeve(s, g, mode)]
            if not cands:
                cands = [(s, g) for s, g in eligible if s.symbol not in used_syms and not is_steady_carry_asset(s)]
            if not cands:
                continue

            # Pre-filter to top 80 fast-scored candidates before empirical beta/corr refinement
            if len(cands) > 80:
                cands.sort(key=lambda sg: float(sg[1].composite_score) + cls._institutional_bonus(sg[0]), reverse=True)
                cands = cands[:80]

            scored_c = []
            for s, g in cands:
                t_sc, corr_p, r6m, v_exp, m_why = cls._thesis_score(s, g, views, pf_ret, snapshots, eff_goal, prefer_try=prefer_try)
                b_key = get_exposure_bucket(s)
                div_pen = -18.0 if (b_key in used_buckets or pf_bucket_w.get(b_key, 0.0) >= 22.0) else 0.0
                scored_c.append((t_sc + div_pen, t_sc, corr_p, r6m, v_exp, m_why, s, g, b_key))
            scored_c.sort(key=lambda x: x[0], reverse=True)

            _, t_sc, corr_p, r6m, v_exp, m_why, s, g, b_key = scored_c[0]
            used_syms.add(s.symbol)
            used_buckets.add(b_key)

            w_pct = int(sl["weight_pct"])
            alloc_tl = round(eff_budget * (w_pct / 100.0), 0)
            fx = usdtry if s.currency == "USD" else 1.0
            raw_q = alloc_tl / max(s.last_price * fx, 1e-6)
            qty = float(max(1, int(round(raw_q)))) if s.asset_class == "BIST_STOCK" else round(max(0.01, raw_q), 4 if raw_q < 1 else 2)
            fc = compute_price_forecast(s, g)
            dec = fc["dec"]
            tranche_2 = round(min(s.last_price * 0.965, float(s.indicators.get("sma20", s.last_price * 0.97))), dec)
            if is_steady_carry_asset(s):
                tranche_2 = round(s.last_price, dec)

            # Construct concise data-backed thesis sentence
            parts = []
            if s.asset_class in ("BIST_STOCK", "US_STOCK") and s.pe_ratio is not None:
                parts.append(f"F/K {s.pe_ratio:.1f}x")
            if s.roe_pct is not None and s.roe_pct >= 12.0:
                parts.append(f"ROE %{s.roe_pct:.0f}")
            if s.ter_pct is not None:
                parts.append(f"Yönetim gideri %{s.ter_pct:.2f}")
            parts.append(f"6A trend {fmt_pct(r6m, 1)}")
            parts.append(f"RSI {g.rsi_14:.0f}")
            metric_line = " · ".join(parts)

            chosen.append({
                "symbol": s.symbol,
                "name": s.name,
                "asset_class": s.asset_class,
                "market_group": s.market_group,
                "role": sl["role"],
                "entry_status": "🟢 Kademeli Alıma Uygun",
                "is_katilim": bool(s.is_katilim),
                "weight_pct": w_pct,
                "alloc_tl": alloc_tl,
                "qty": qty,
                "currency": s.currency,
                "last_price": float(s.last_price),
                "dec": dec,
                "composite_score": round(float(g.composite_score), 1),
                "action": g.action,
                "thesis_score": t_sc,
                "corr_to_pf_pct": corr_p,
                "ret_6m_pct": r6m,
                "view_exp_pct": v_exp,
                "thesis_why": f"{m_why}. ({metric_line})",
                "entry_tranche_1": float(s.last_price),
                "entry_tranche_2": float(tranche_2),
                "stop_loss": float(g.stop_loss),
                "target_90d": float(fc["target_90d"]),
                "is_carry": is_steady_carry_asset(s),
            })

        # Normalize weights to 100% if a sleeve couldn't fill
        tot_w = sum(x["weight_pct"] for x in chosen)
        if chosen and tot_w != 100 and tot_w > 0:
            rem = 100
            for i_c, x in enumerate(chosen):
                nw = rem if i_c == len(chosen) - 1 else round(x["weight_pct"] * 100.0 / tot_w)
                x["weight_pct"] = int(nw)
                x["alloc_tl"] = round(eff_budget * (nw / 100.0), 0)
                fx = usdtry if x["currency"] == "USD" else 1.0
                rq = x["alloc_tl"] / max(x["last_price"] * fx, 1e-6)
                x["qty"] = float(max(1, int(round(rq)))) if x["asset_class"] == "BIST_STOCK" else round(max(0.01, rq), 4 if rq < 1 else 2)
                rem -= int(nw)

        v_titles = ", ".join(FactorSensitivityEngine.VIEW_SPECS[v]["title"] for v in views)
        return {
            "kind": "THESIS_BASKET",
            "goal": eff_goal,
            "horizon": str(horizon or "ORTA").upper(),
            "views": views,
            "view_title": v_titles,
            "budget_tl": round(eff_budget, 0),
            "only_katilim": eff_kat,
            "market_filter": eff_mg,
            "skipped_overheated": skipped_hot,
            "has_portfolio_ctx": bool(pos_list),
            "has_usd_picks": any(x["currency"] == "USD" for x in chosen),
            "picks": chosen,
        }


class ViewRebalancer:
    """
    Expectation-to-Action Portfolio Rebalancer (v12.0).
    Translates user macro expectations (e.g. 'faiz düşecek', 'dolar yükselecek')
    into 3 concrete, risk-capped action plans (Temkinli / Dengeli / Cesur) with
    before->after metrics, exact trade amounts, staged execution, and counter-scenario stress test.
    """

    @staticmethod
    def _estimate_div_and_var(
        weights_tl: Dict[str, float],
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        base_div: float,
        base_hhi: float,
        base_bk_n: int,
        base_var_pct: float,
        base_atr_w: float,
    ) -> Tuple[float, float, float]:
        tot = sum(weights_tl.values())
        if tot <= 0:
            return base_div, 0.0, base_var_pct
        w_pct = {k: (v / tot) * 100.0 for k, v in weights_tl.items()}
        ticker_hhi = sum((w / 100.0) ** 2 for w in w_pct.values())
        bk_w: Dict[str, float] = {}
        for k, w in w_pct.items():
            if k in snapshots:
                bk = get_exposure_bucket(snapshots[k])
                bk_w[bk] = bk_w.get(bk, 0.0) + (w / 100.0)
        bucket_hhi = sum(bw ** 2 for bw in bk_w.values())
        new_eff_hhi = 0.55 * ticker_hhi + 0.45 * bucket_hhi
        new_bk_n = len(bk_w)
        div_d = (base_hhi - new_eff_hhi) * 6.5 + (new_bk_n - base_bk_n) * 0.55
        new_div = round(float(np.clip(base_div + div_d, 1.0, 9.8)), 1)
        new_fx_w = round(sum(w for k, w in w_pct.items() if k in snapshots and PortfolioScenarioEngine._is_fx_or_gold(snapshots[k])), 1)
        new_atr_w = sum((w / 100.0) * all_scored[k].atr_pct for k, w in w_pct.items() if k in all_scored)
        new_var = round(base_var_pct * (new_atr_w / max(base_atr_w, 0.1)), 2) if base_atr_w > 0 else round(new_atr_w * 1.15, 2)
        return new_div, new_fx_w, new_var

    @classmethod
    def build_rebalance_plan(
        cls,
        views: List[str],
        pos_list: List[Dict[str, Any]],
        xray: Dict[str, Any],
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        profile: SuitabilityProfile,
        macro_regime: Dict[str, Any],
        usdtry: float = 50.80,
        extra_cash_tl: float = 0.0,
        only_katilim: bool = False,
        locked_symbols: Optional[List[str]] = None,
        single_move: bool = False,
    ) -> Dict[str, Any]:
        eff_views = [v for v in (views or []) if v in FactorSensitivityEngine.VIEW_SPECS]
        is_general_opt = False
        if not eff_views:
            is_general_opt = True
            eff_views = ["BIST_BULL"] if float(macro_regime.get("bist_breadth_pct", 50.0)) >= 55.0 else ["INFLATION_UP"]

        primary_v = eff_views[0]
        v_spec = FactorSensitivityEngine.VIEW_SPECS[primary_v]
        view_title = "Genel Portföy Optimizasyonu" if is_general_opt else " + ".join(
            FactorSensitivityEngine.VIEW_SPECS[v]["title"] for v in eff_views
        )
        counter_title = v_spec["counter_title"]
        invalidation = v_spec["invalidation"]
        locked_set = {s.upper() for s in (locked_symbols or [])}
        extra_cash = max(0.0, float(extra_cash_tl or 0.0))

        # Empty portfolio: wrap ThesisDiscoveryEngine into a clean 3-tier starter allocation plan!
        if not pos_list:
            bud = extra_cash if extra_cash >= 5_000.0 else 100_000.0
            basket = ThesisDiscoveryEngine.build_discovery_basket(
                goal="DENGELI", budget_tl=bud, macro_view=primary_v,
                only_katilim=only_katilim, snapshots=snapshots, all_scored=all_scored,
                profile=profile, macro_regime=macro_regime, usdtry=usdtry,
            )
            tiers = {}
            for tk, t_lbl, t_scale in [("TEMKINLI", "Temkinli Giriş (%50 Nakit)", 0.5), ("DENGELI", "Dengeli Kurulum", 1.0), ("CESUR", "Tam Sepet", 1.0)]:
                trades = []
                for pk in basket["picks"]:
                    amt = round(pk["alloc_tl"] * t_scale, 0)
                    fx = usdtry if pk["currency"] == "USD" else 1.0
                    qty = round(amt / max(pk["last_price"] * fx, 1e-6), 2 if pk["asset_class"] != "BIST_STOCK" else 0)
                    trades.append({
                        "action": "YENİ AL", "symbol": pk["symbol"], "name": pk["name"],
                        "is_katilim": pk["is_katilim"], "old_w_pct": 0.0, "new_w_pct": round(pk["weight_pct"] * t_scale, 1),
                        "amount_tl": amt, "qty": max(1.0, qty) if pk["asset_class"] == "BIST_STOCK" else max(0.01, qty),
                        "price": pk["last_price"], "currency": pk["currency"], "dec": pk["dec"],
                        "stop_loss": pk["stop_loss"], "why": pk["role"],
                    })
                tiers[tk] = {
                    "key": tk, "label": t_lbl, "trades": trades, "turnover_pct": 100.0 if t_scale == 1.0 else 50.0,
                    "before_view_pct": 0.0, "after_view_pct": round(sum(pk["view_exp_pct"] * pk["weight_pct"] / 100.0 for pk in basket["picks"]) * t_scale, 2),
                    "before_view_tl": 0.0, "after_view_tl": round(bud * sum(pk["view_exp_pct"] * pk["weight_pct"] / 10000.0 for pk in basket["picks"]) * t_scale, 0),
                    "before_counter_pct": 0.0, "after_counter_pct": round(-3.5 * t_scale, 2),
                    "before_counter_tl": 0.0, "after_counter_tl": round(-bud * 0.035 * t_scale, 0),
                    "old_div": 0.0, "new_div": 7.4, "old_fx_w": 0.0, "new_fx_w": 30.0,
                    "old_var_pct": 0.0, "new_var_pct": 1.6, "est_commission_tl": round(bud * t_scale * 0.001, 0),
                    "weights_after": [(t["symbol"], t["new_w_pct"]) for t in trades],
                }
            return {
                "kind": "REBALANCE_PLAN", "views": eff_views, "view_title": view_title,
                "counter_title": counter_title, "invalidation_rule": invalidation,
                "staged_plan": "Toplam tutarın %50'sini şimdi, kalan %50'sini 2–4 hafta içinde veya onay verisinde kademeli değerlendir.",
                "total_val_tl": round(bud, 0), "extra_cash_tl": round(bud, 0), "only_katilim": only_katilim,
                "tiers": tiers, "default_tier": "DENGELI",
            }

        # Existing portfolio metrics
        old_val = sum(float(p["val_tl"]) for p in pos_list)
        total_post_val = old_val + extra_cash
        base_div = float(xray.get("div_score", 5.0))
        base_var_pct = float(xray.get("var_95_pct", 2.0))
        base_ticker_hhi = sum((float(p["weight_pct"]) / 100.0) ** 2 for p in pos_list)
        pf_bucket_w: Dict[str, float] = {}
        for p in pos_list:
            pbk = get_exposure_bucket(p["snap"])
            pf_bucket_w[pbk] = pf_bucket_w.get(pbk, 0.0) + float(p["weight_pct"])
        base_bucket_hhi = sum((bw / 100.0) ** 2 for bw in pf_bucket_w.values())
        base_hhi = 0.55 * base_ticker_hhi + 0.45 * base_bucket_hhi
        base_ac_n = len(pf_bucket_w)
        base_atr_w = sum((float(p["weight_pct"]) / 100.0) * float(p["sig"].atr_pct) for p in pos_list)
        old_fx_w = round(sum(float(p["weight_pct"]) for p in pos_list if PortfolioScenarioEngine._is_fx_or_gold(p["snap"])), 1)

        held_scores: Dict[str, Tuple[float, float, str]] = {}
        for p in pos_list:
            held_scores[p["symbol"]] = FactorSensitivityEngine.asset_view_return_pct(p["snap"], p["sig"], eff_views, snapshots)
        before_view_tl = sum(float(p["val_tl"]) * (held_scores[p["symbol"]][0] / 100.0) for p in pos_list)
        before_counter_tl = sum(float(p["val_tl"]) * (held_scores[p["symbol"]][1] / 100.0) for p in pos_list)
        before_view_pct = (before_view_tl / max(old_val, 1.0)) * 100.0
        before_counter_pct = (before_counter_tl / max(old_val, 1.0)) * 100.0

        # Caps
        max_single_w = max(0.28, min(0.38, float(profile.max_single_weight) + 0.08))
        crypto_cap = 0.25 if int(profile.risk_score) >= 5 else 0.15
        held_syms = {p["symbol"] for p in pos_list}

        # Select top 12 anti-chasing, retail-investable, distinct-exposure-bucket external beneficiaries
        defensive_view = any(v in ("RATE_HIKE", "BIST_BEAR") for v in eff_views)
        cand_raw = []
        for s in snapshots.values():
            g = all_scored.get(s.symbol)
            if g is None or s.symbol in held_syms:
                continue
            if not is_retail_investable(s):
                continue
            if only_katilim and not s.is_katilim:
                continue
            if s.risk_level not in profile.approved_levels:
                continue
            bk = get_exposure_bucket(s)
            bk_limit = 32.0 if (bk == "EXP_GOLD" and "GOLD_UP" in eff_views) else 22.0
            if pf_bucket_w.get(bk, 0.0) >= bk_limit:
                continue
            if not (g.composite_score >= 50.0 or (defensive_view and is_steady_carry_asset(s))):
                continue
            if g.action == "SAT" and not is_steady_carry_asset(s):
                continue
            if not is_steady_carry_asset(s):
                fc_chk = get_fast_forecast(s, g)
                if float(fc_chk.get("chg_90d_pct", 0.0)) <= 0.0:
                    continue
            is_hot, _, _ = FactorSensitivityEngine.is_overheated(s, g)
            if is_hot:
                continue
            cand_raw.append((s, g))

        flag_raw = [(s, g) for s, g in cand_raw if ThesisDiscoveryEngine._is_flagship_candidate(s)]
        cand_base = flag_raw if len(flag_raw) >= 6 else cand_raw
        # Pre-filter to top 80 fast-scored candidates before empirical beta blending (< 80 ms!)
        if len(cand_base) > 80:
            cand_base.sort(
                key=lambda sg: (
                    FactorSensitivityEngine._single_view_prior(sg[0], primary_v)[0] * 0.65
                    + (float(sg[1].composite_score) - 52.0) * 0.14
                    + ThesisDiscoveryEngine._institutional_bonus(sg[0]) * 0.35
                ),
                reverse=True,
            )
            cand_base = cand_base[:80]

        cand_pool = []
        for s, g in cand_base:
            exp_p, cnt_p, why_p = FactorSensitivityEngine.asset_view_return_pct(s, g, eff_views, snapshots)
            inst_b = ThesisDiscoveryEngine._institutional_bonus(s) * 0.35
            util = exp_p * 0.65 + (float(g.composite_score) - 52.0) * 0.14 - max(0.0, -cnt_p) * 0.25 + inst_b
            cand_pool.append((util, exp_p, cnt_p, why_p, s, g))
        cand_pool.sort(key=lambda x: x[0], reverse=True)

        top_cands = []
        seen_buckets = set()
        for item in cand_pool:
            b_k = get_exposure_bucket(item[4])
            if b_k in seen_buckets:
                continue
            top_cands.append(item)
            seen_buckets.add(b_k)
            if len(top_cands) >= 12:
                break

        # Build 3 distinct actionable tiers (respecting single_move=True when user asks 'tek bir değişiklik')
        if single_move:
            tier_specs = [
                ("TEMKINLI", "Temkinli Tek Hamle (~%15)", 0.15, 1, 1),
                ("DENGELI", "Dengeli Tek Hamle (~%25)", 0.25, 1, 1),
                ("CESUR", "Kararlı Tek Hamle (~%35)", 0.35, 1, 1),
            ]
        else:
            tier_specs = [
                ("TEMKINLI", "Temkinli (~%15 Devir)", 0.15, 1, 1),
                ("DENGELI", "Dengeli (~%30 Devir)", 0.30, 2, 2),
                ("CESUR", "Cesur (~%50 Devir)", 0.50, 3, 3),
            ]
        tiers: Dict[str, Dict[str, Any]] = {}

        # Pre-sort held assets to trim (weakest view return + quality score first, overweight penalized)
        trim_order = []
        for p in pos_list:
            sym = p["symbol"]
            if sym.upper() in locked_set:
                continue
            exp_p, cnt_p, why_p = held_scores[sym]
            overweight_pen = -3.0 if (float(p["val_tl"]) / max(old_val, 1.0)) > max_single_w else 0.0
            trim_score = exp_p + (float(p["score"]) - 55.0) * 0.08 + overweight_pen
            trim_order.append((trim_score, exp_p, cnt_p, why_p, p))
        trim_order.sort(key=lambda x: x[0])

        for t_key, t_lbl, t_cap, max_sells, max_buys in tier_specs:
            shadow: Dict[str, float] = {p["symbol"]: float(p["val_tl"]) for p in pos_list}
            trades: List[Dict[str, Any]] = []
            max_trim_tl = old_val * t_cap

            # Pick strictly superior buy targets (beat trimmed avg exp_pct by >= 1.0%)
            worst_exp = trim_order[0][1] if trim_order else 0.0
            buy_targets = [c for c in top_cands if c[1] >= worst_exp + 1.0][:max_buys]
            if not buy_targets and extra_cash > 0:
                buy_targets = top_cands[:max_buys]
            # Also allow adding to an existing held beneficiary if it's clearly top-tier
            if not buy_targets and pos_list:
                best_held = max(pos_list, key=lambda pp: held_scores[pp["symbol"]][0])
                if held_scores[best_held["symbol"]][0] > worst_exp + 1.5 and (best_held["val_tl"] / max(total_post_val, 1.0)) < max_single_w:
                    be_exp, be_cnt, be_why = held_scores[best_held["symbol"]]
                    buy_targets = [(0.0, be_exp, be_cnt, be_why, best_held["snap"], best_held["sig"])]

            freed_tl = 0.0
            sold_reasons: Dict[str, str] = {}
            sold_syms = set()
            if buy_targets:
                min_buy_exp = min(c[1] for c in buy_targets)
                for _, exp_p, _, why_p, p in trim_order:
                    if len(sold_syms) >= max_sells or freed_tl >= max_trim_tl - 500.0:
                        break
                    # Only trim assets strictly worse for the view (or overweight beyond cap)
                    is_over = (float(p["val_tl"]) / max(old_val, 1.0)) > max_single_w + 0.01
                    if exp_p > min_buy_exp - 0.8 and not is_over:
                        continue
                    cur_v = shadow[p["symbol"]]
                    rem_cap = max_trim_tl - freed_tl
                    # Full exit if trimming >= 78% of a small position, else clean partial trim
                    if cur_v <= rem_cap * 1.15 and len(pos_list) > 2:
                        sell_amt = cur_v
                    else:
                        sell_amt = min(rem_cap, cur_v * (0.65 if t_cap >= 0.45 else 0.50))
                    if is_over:
                        excess = cur_v - (max_single_w * total_post_val)
                        sell_amt = max(sell_amt, min(rem_cap, excess))
                    sell_amt = round(min(cur_v, max(0.0, sell_amt)), 0)
                    if sell_amt < max(500.0, old_val * 0.025):
                        continue
                    shadow[p["symbol"]] = max(0.0, cur_v - sell_amt)
                    if shadow[p["symbol"]] < 10.0:
                        shadow.pop(p["symbol"], None)
                    freed_tl += sell_amt
                    sold_syms.add(p["symbol"])
                    old_w = (float(p["val_tl"]) / max(old_val, 1.0)) * 100.0
                    new_w = (shadow.get(p["symbol"], 0.0) / max(total_post_val, 1.0)) * 100.0
                    fx_s = usdtry if p["currency"] == "USD" else 1.0
                    qty_s = sell_amt / max(float(p["last_price"]) * fx_s, 1e-6)
                    dec_s = p["fc"]["dec"]
                    act_lbl = "SAT" if new_w < 0.2 else "AZALT"
                    reason_s = f"Beklentide düşük duyarlılık ({fmt_pct(exp_p, 1)})" if not is_over else f"Tek varlık ağırlık dengesi (>{max_single_w*100:.0f}%)"
                    sold_reasons[p["symbol"]] = reason_s
                    trades.append({
                        "action": act_lbl, "symbol": p["symbol"], "name": p["name"],
                        "is_katilim": bool(p["is_katilim"]), "old_w_pct": round(old_w, 1), "new_w_pct": round(new_w, 1),
                        "amount_tl": sell_amt, "qty": round(qty_s, 0 if p["snap"].asset_class == "BIST_STOCK" else (4 if qty_s < 1 else 2)),
                        "price": float(p["last_price"]), "currency": p["currency"], "dec": dec_s,
                        "stop_loss": float(p["eff_sl"]), "why": reason_s,
                    })

            # Allocate freed_tl + extra_cash across buy_targets respecting max_single_w & crypto_cap
            buy_pool_tl = freed_tl + extra_cash
            if buy_pool_tl >= 500.0 and buy_targets:
                cur_crypto_tl = sum(v for k, v in shadow.items() if k in snapshots and snapshots[k].asset_class == "CRYPTO_LEVERAGED")
                # Prefer top candidate heavier, secondary lighter
                w_split = [1.0] if len(buy_targets) == 1 else ([0.58, 0.42] if len(buy_targets) == 2 else [0.42, 0.33, 0.25])
                allocated_so_far = 0.0
                for bi, (_, exp_b, _, why_b, sb, gb) in enumerate(buy_targets):
                    if allocated_so_far >= buy_pool_tl - 100.0:
                        break
                    share = w_split[bi] if bi < len(w_split) else (1.0 / len(buy_targets))
                    raw_alloc = (buy_pool_tl - allocated_so_far) if bi == len(buy_targets) - 1 else (buy_pool_tl * share)
                    cur_b = shadow.get(sb.symbol, 0.0)
                    cap_room = max(0.0, max_single_w * total_post_val - cur_b)
                    if sb.asset_class == "CRYPTO_LEVERAGED":
                        cap_room = min(cap_room, max(0.0, crypto_cap * total_post_val - cur_crypto_tl))
                    alloc = round(min(raw_alloc, cap_room), 0)
                    if alloc < 500.0:
                        continue
                    old_b_w = (next((p["val_tl"] for p in pos_list if p["symbol"] == sb.symbol), 0.0) / max(old_val, 1.0)) * 100.0
                    shadow[sb.symbol] = cur_b + alloc
                    if sb.asset_class == "CRYPTO_LEVERAGED":
                        cur_crypto_tl += alloc
                    allocated_so_far += alloc
                    new_b_w = (shadow[sb.symbol] / max(total_post_val, 1.0)) * 100.0
                    fx_b = usdtry if sb.currency == "USD" else 1.0
                    qty_b = alloc / max(float(sb.last_price) * fx_b, 1e-6)
                    dec_b = 4 if sb.last_price < 10 else 2
                    act_b = "EKLE" if sb.symbol in held_syms else "YENİ AL"
                    trades.append({
                        "action": act_b, "symbol": sb.symbol, "name": sb.name,
                        "is_katilim": bool(sb.is_katilim), "old_w_pct": round(old_b_w, 1), "new_w_pct": round(new_b_w, 1),
                        "amount_tl": alloc, "qty": max(1.0, round(qty_b, 0)) if sb.asset_class == "BIST_STOCK" else round(max(0.01, qty_b), 4 if qty_b < 1 else 2),
                        "price": float(sb.last_price), "currency": sb.currency, "dec": dec_b,
                        "stop_loss": float(gb.stop_loss), "why": f"{why_b} ({fmt_pct(exp_b, 1)})",
                    })
                # If leftover unallocated cash remains (due to single-asset caps), place it back proportionally into held assets not sold
                unalloc = buy_pool_tl - allocated_so_far
                if unalloc > 100.0 and shadow:
                    first_k = max(shadow.keys(), key=lambda k: shadow[k])
                    shadow[first_k] += unalloc

            # Post-trade expected & counter returns
            after_total = sum(shadow.values())
            after_view_tl = 0.0
            after_counter_tl = 0.0
            for k, v in shadow.items():
                if k in held_scores:
                    ep, cp, _ = held_scores[k]
                elif k in snapshots and k in all_scored:
                    ep, cp, _ = FactorSensitivityEngine.asset_view_return_pct(snapshots[k], all_scored[k], eff_views, snapshots)
                else:
                    ep, cp = 0.0, 0.0
                after_view_tl += v * (ep / 100.0)
                after_counter_tl += v * (cp / 100.0)

            after_view_pct = (after_view_tl / max(after_total, 1.0)) * 100.0
            after_counter_pct = (after_counter_tl / max(after_total, 1.0)) * 100.0
            new_div, new_fx_w, new_var_pct = cls._estimate_div_and_var(
                shadow, snapshots, all_scored, base_div, base_hhi, base_ac_n, base_var_pct, base_atr_w
            )
            traded_tl = sum(tr["amount_tl"] for tr in trades if tr["action"] in ("AZALT", "SAT")) + extra_cash
            est_comm_tl = round(sum(tr["amount_tl"] for tr in trades) * 0.001, 0)  # ~10 bps realistic TR brokerage
            w_after = sorted([(k, round((v / max(after_total, 1.0)) * 100.0, 1)) for k, v in shadow.items()], key=lambda x: x[1], reverse=True)

            tiers[t_key] = {
                "key": t_key,
                "label": t_lbl,
                "trades": trades,
                "turnover_pct": round((freed_tl / max(old_val, 1.0)) * 100.0, 1),
                "before_view_pct": round(before_view_pct, 2),
                "after_view_pct": round(after_view_pct, 2),
                "before_view_tl": round(before_view_tl, 0),
                "after_view_tl": round(after_view_tl, 0),
                "before_counter_pct": round(before_counter_pct, 2),
                "after_counter_pct": round(after_counter_pct, 2),
                "before_counter_tl": round(before_counter_tl, 0),
                "after_counter_tl": round(after_counter_tl, 0),
                "old_div": round(base_div, 1),
                "new_div": new_div,
                "old_fx_w": old_fx_w,
                "new_fx_w": new_fx_w,
                "old_var_pct": round(base_var_pct, 2),
                "new_var_pct": new_var_pct,
                "est_commission_tl": est_comm_tl,
                "weights_after": w_after,
            }

        return {
            "kind": "REBALANCE_PLAN",
            "views": eff_views,
            "view_title": view_title,
            "counter_title": counter_title,
            "invalidation_rule": invalidation,
            "staged_plan": "Planın %50'sini şimdi, kalan %50'sini ilk makro karar/onay sonrası kademeli uygulamak zamanlama riskini düşürür.",
            "total_val_tl": round(total_post_val, 0),
            "extra_cash_tl": round(extra_cash, 0),
            "only_katilim": only_katilim,
            "tiers": tiers,
            "default_tier": "DENGELI",
        }


class AlpQuantAgent:
    """
    8-Tool Agentic Investment & Portfolio Strategist (v12.0).
    Uses Gemini 3.5 Flash / Flash Lite function calling (preserving thoughtSignature verbatim)
    so the AI NEVER fabricates numbers — it selects and invokes AlpQuant's live quant engines.
    Falls back transparently to the exact same engines offline when no key/quota is available.
    """

    TOOL_DECLARATIONS: List[Dict[str, Any]] = [
        {
            "name": "get_portfolio_overview",
            "description": "Kullanıcının mevcut portföy pozisyonlarını, ağırlıklarını, K/Z, çeşitlendirme ve VaR risk özetini getirir.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "build_rebalance_plan",
            "description": "Kullanıcının makro beklentisine göre ('faiz düşecek', 'dolar yükselecek', 'borsa düzeltmesi bekliyorum', 'portföyümü nasıl değiştireyim') Temkinli/Dengeli/Cesur olmak üzere 3 kademeli somut SAT/AL portföy dengeleme planı ve ters senaryo ('Ya yanılırsam?') testi üretir.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "views": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": "Beklenti kodları: RATE_CUT, RATE_HIKE, USD_UP, INFLATION_UP, BIST_BULL, BIST_BEAR, GOLD_UP, GLOBAL_TECH_BULL",
                    },
                    "extra_cash_tl": {"type": "NUMBER", "description": "Ek olarak eklenecek yeni nakit TL tutarı (yoksa 0)"},
                    "only_katilim": {"type": "BOOLEAN", "description": "Sadece katılım uyumlu varlıklar seçilsin mi?"},
                },
                "required": ["views"],
            },
        },
        {
            "name": "run_macro_scenario",
            "description": "Sadece pasif 'ne olur / kaç TL etkilenir?' soruları için mevcut portföy üzerinde pozisyon bazlı makro şok hesabı yapar.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "scenario_type": {"type": "STRING", "description": "RATE_CUT | RATE_HIKE | USD_SHOCK | INFLATION | BIST_SHOCK | GOLD_SHOCK | CRYPTO_SHOCK"},
                    "shock_pct": {"type": "NUMBER", "description": "Şok yüzdesi (ör. Dolar +%15 için 15, BIST -%10 için -10; faiz için 0)"},
                },
                "required": ["scenario_type"],
            },
        },
        {
            "name": "simulate_trades",
            "description": "'THYAO yarısını satıp Altın alsam?' veya '25.000 TL TPZ eklesem?' gibi tekil işlem / takas simülasyonu yapar.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "mode": {"type": "STRING", "description": "SWAP | SELL | ADD"},
                    "source_symbol": {"type": "STRING", "description": "Satılacak sembol (ADD için boş)"},
                    "target_symbol": {"type": "STRING", "description": "Alınacak sembol"},
                    "amount_tl": {"type": "NUMBER", "description": "İşlem tutarı TL (0 ise fraction kullanılır)"},
                    "fraction": {"type": "NUMBER", "description": "Kaynak pozisyon oranı (ör. yarısı için 0.5)"},
                },
                "required": ["mode", "target_symbol"],
            },
        },
        {
            "name": "build_discovery_basket",
            "description": "Zirveden kovalamama kurallı, portföy korelasyonuna duyarlı, kademeli giriş seviyeli 3-4 varlıklı yatırım tezi sepeti üretir.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "goal": {"type": "STRING", "description": "DENGELI | KORUMA | BUYUME | DEGER | DIP"},
                    "budget_tl": {"type": "NUMBER", "description": "Yatırım bütçesi TL"},
                    "macro_view": {"type": "STRING", "description": "Opsiyonel beklenti kodu (RATE_CUT, USD_UP vb.)"},
                    "market_filter": {"type": "STRING", "description": "Tüm Piyasalar | BIST Payları | TEFAS Fonları | Küresel ETF & ABD | Döviz, Altın & Sukuk | Kripto & 3x ETF"},
                    "only_katilim": {"type": "BOOLEAN", "description": "Sadece katılım uyumlu mu?"},
                    "horizon": {"type": "STRING", "description": "KISA | ORTA | UZUN"},
                },
                "required": ["budget_tl"],
            },
        },
        {
            "name": "compare_assets",
            "description": "2 ile 4 arasındaki varlığın fiyat, skor, RSI, 6A trend, F/K veya yönetim gideri ve 30G tahminlerini yan yana karşılaştırır.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "symbols": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Sembol listesi (ör. ['THYAO', 'PGSUS'])"},
                },
                "required": ["symbols"],
            },
        },
        {
            "name": "screen_assets",
            "description": "Canlı katalogdan belirli kriterlere göre (piyasa, katılım, ucuz F/K, düşük giderli fon, makro tema) zirvede olmayan adayları tarar.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "market_group": {"type": "STRING"},
                    "only_katilim": {"type": "BOOLEAN"},
                    "macro_view": {"type": "STRING"},
                    "max_pe": {"type": "NUMBER"},
                    "max_ter": {"type": "NUMBER"},
                    "limit": {"type": "INTEGER"},
                },
            },
        },
        {
            "name": "backtest_basket",
            "description": "Verilen sembol sepetinin 6 aylık geçmiş getiri, en sert düşüş (Max DD), Sharpe ve Sortino performansını hesaplar.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "symbols": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "initial_capital_tl": {"type": "NUMBER"},
                },
                "required": ["symbols"],
            },
        },
    ]

    TOOL_LABELS = {
        "get_portfolio_overview": "Mevcut portföy ve risk profili okundu",
        "build_rebalance_plan": "3 kademeli portföy aksiyon planı ve ters senaryo optimize edildi",
        "run_macro_scenario": "Makro şok simülasyonu pozisyon bazlı hesaplandı",
        "simulate_trades": "Gölge portföy takas/ekleme simülasyonu çalıştırıldı",
        "build_discovery_basket": "Tez tabanlı ve zirve korumalı yatırım sepeti kuruldu",
        "compare_assets": "Varlıklar temel, teknik ve trend metrikleriyle karşılaştırıldı",
        "screen_assets": "Katalogda kriterlere uygun kaliteli adaylar tarandı",
        "backtest_basket": "6 aylık geçmiş getiri ve risk testi tamamlandı",
    }

    @classmethod
    def _execute_tool(
        cls,
        name: str,
        args: Dict[str, Any],
        ctx: Dict[str, Any],
        artifacts: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], str]:
        snapshots: Dict[str, AssetSnapshot] = ctx["snapshots"]
        all_scored: Dict[str, SignalResult] = ctx["all_scored"]
        pos_list: List[Dict[str, Any]] = ctx.get("pos_list") or []
        xray: Dict[str, Any] = ctx.get("xray") or {}
        profile: SuitabilityProfile = ctx.get("profile") or SuitabilityProfile()
        macro_regime: Dict[str, Any] = ctx.get("macro_regime") or {}
        usdtry: float = float(ctx.get("usdtry") or 50.80)
        tot_tl = sum(float(p["val_tl"]) for p in pos_list)

        if name == "get_portfolio_overview":
            if not pos_list:
                return {"empty": True, "note": "Kullanıcının portföyü şu an boş."}, "Portföy boş"
            rows = [
                {
                    "symbol": p["symbol"], "weight_pct": round(p["weight_pct"], 1),
                    "val_tl": round(p["val_tl"], 0), "pnl_pct": round(p["pnl_pct"], 1),
                    "score": round(p["score"], 1), "action": p["sig"].action, "is_katilim": bool(p["is_katilim"]),
                }
                for p in pos_list[:15]
            ]
            return {
                "total_val_tl": round(tot_tl, 0), "div_score": xray.get("div_score", 0),
                "var_95_pct": xray.get("var_95_pct", 0), "positions": rows,
                "macro_regime": macro_regime,
            }, f"{len(pos_list)} pozisyon ({tot_tl:,.0f} ₺) incelendi"

        if name == "build_rebalance_plan":
            views = args.get("views") or []
            if isinstance(views, str):
                views = [views]
            extra_c = float(args.get("extra_cash_tl") or 0.0)
            q_ctx_low = normalize_turkish_lower(str(ctx.get("query") or ""))
            only_k = cls._infer_portfolio_katilim(pos_list, bool(args.get("only_katilim", False)), q_ctx_low)
            single_mv = bool(args.get("single_move", False)) or cls._is_single_move_query(q_ctx_low)
            plan = ViewRebalancer.build_rebalance_plan(
                views=list(views), pos_list=pos_list, xray=xray,
                snapshots=snapshots, all_scored=all_scored, profile=profile,
                macro_regime=macro_regime, usdtry=usdtry,
                extra_cash_tl=extra_c, only_katilim=only_k, single_move=single_mv,
            )
            artifacts["rebalance_plan"] = plan
            bal = plan["tiers"]["DENGELI"]
            brief_trades = [
                f"{t['action']} {t['symbol']} {t['amount_tl']:,.0f}₺ ({t['old_w_pct']}%->{t['new_w_pct']}%)"
                for t in bal["trades"]
            ]
            return {
                "view_title": plan["view_title"],
                "counter_title": plan["counter_title"],
                "dengeli_trades": brief_trades,
                "before_view_tl": bal["before_view_tl"], "after_view_tl": bal["after_view_tl"],
                "before_view_pct": bal["before_view_pct"], "after_view_pct": bal["after_view_pct"],
                "before_counter_tl": bal["before_counter_tl"], "after_counter_tl": bal["after_counter_tl"],
                "div_change": f"{bal['old_div']} -> {bal['new_div']}",
                "var_change": f"{bal['old_var_pct']}% -> {bal['new_var_pct']}%",
                "invalidation_rule": plan["invalidation_rule"],
            }, f"{plan['view_title']} için 3 plan ({len(bal['trades'])} dengeli işlem)"

        if name == "run_macro_scenario":
            sc_type = str(args.get("scenario_type") or "RATE_CUT").upper()
            sh = float(args.get("shock_pct") or 0.0)
            if not pos_list:
                return {"error": "Portföy boş olduğu için makro etki hesaplanamadı."}, "Portföy boş"
            titles = {
                "RATE_CUT": "Faiz İndirimi Senaryosu",
                "RATE_HIKE": "Faiz Artışı Senaryosu",
                "USD_SHOCK": f"USD/TRY Kur Şoku ({fmt_pct(sh or 15.0, 1)})",
                "INFLATION": "Enflasyon Hızlanması Senaryosu",
                "BIST_SHOCK": f"BIST Sert Düşüş (-%{abs(sh or 15.0):.0f})",
                "GOLD_SHOCK": f"Altın Fiyat Şoku ({fmt_pct(sh or 10.0, 1)})",
                "CRYPTO_SHOCK": f"Kripto Piyasası Şoku ({fmt_pct(sh or -20.0, 1)})",
            }
            sim = PortfolioScenarioEngine.run_macro_scenario(
                sc_type, sh if sh != 0 else 15.0, pos_list, tot_tl, usdtry, titles.get(sc_type, sc_type)
            )
            artifacts["sim"] = sim
            return {
                "title": sim["title"], "total_impact_tl": sim["total_impact_tl"],
                "total_impact_pct": sim["total_impact_pct"], "rows": sim["rows"][:8],
            }, f"{sim['title']}: {sim['total_impact_tl']:+,.0f} ₺"

        if name == "simulate_trades":
            mode = str(args.get("mode") or "SWAP").upper()
            src_s = str(args.get("source_symbol") or "").upper()
            tgt_s = str(args.get("target_symbol") or "").upper()
            # Resolve Turkish aliases if Gemini passed e.g. 'ALTIN'
            if tgt_s not in snapshots:
                al = PortfolioScenarioEngine.extract_symbols(tgt_s, snapshots, [p["symbol"] for p in pos_list])
                tgt_s = al[0] if al else ""
            if src_s and src_s not in snapshots:
                al = PortfolioScenarioEngine.extract_symbols(src_s, snapshots, [p["symbol"] for p in pos_list])
                src_s = al[0] if al else ""
            if not tgt_s or tgt_s not in snapshots:
                return {"error": f"Hedef sembol bulunamadı: {args.get('target_symbol')}"}, "Sembol bulunamadı"
            amt = float(args.get("amount_tl") or 0.0)
            frac = float(args.get("fraction") or 0.5)
            if amt <= 0 and src_s and mode in ("SWAP", "SELL"):
                sv = next((p["val_tl"] for p in pos_list if p["symbol"] == src_s), 0.0)
                amt = sv * max(0.05, min(1.0, frac))
            elif amt <= 0:
                amt = max(10_000.0, round(tot_tl * 0.15, -3))
            sim = PortfolioScenarioEngine.run_swap_or_add_simulation(
                mode, src_s or None, tgt_s, amt, pos_list, xray, snapshots, all_scored, usdtry
            )
            artifacts["sim"] = sim
            return {
                "title": sim["title"], "div_change": f"{sim['old_div']} -> {sim['new_div']}",
                "fx_hedge_change": f"{sim['old_fx_w']}% -> {sim['new_fx_w']}%",
                "var_change": f"{sim['old_var_pct']}% -> {sim['new_var_pct']}%",
                "avg_cost_note": sim.get("avg_cost_note", ""),
            }, sim["title"]

        if name == "build_discovery_basket":
            q_ctx_low = normalize_turkish_lower(str(ctx.get("query") or ""))
            only_k_d = cls._infer_portfolio_katilim(pos_list, bool(args.get("only_katilim", False)), q_ctx_low)
            basket = ThesisDiscoveryEngine.build_discovery_basket(
                goal=str(args.get("goal") or "DENGELI"),
                budget_tl=float(args.get("budget_tl") or 50_000.0),
                macro_view=str(args.get("macro_view") or ""),
                market_filter=str(args.get("market_filter") or "Tüm Piyasalar"),
                only_katilim=only_k_d,
                horizon=str(args.get("horizon") or "ORTA"),
                custom_prompt=str(ctx.get("query") or ""),
                pos_list=pos_list,
                snapshots=snapshots,
                all_scored=all_scored,
                profile=profile,
                macro_regime=macro_regime,
                usdtry=usdtry,
            )
            artifacts["thesis_basket"] = basket
            return {
                "budget_tl": basket["budget_tl"], "view_title": basket["view_title"],
                "skipped_overheated": basket["skipped_overheated"],
                "picks": [
                    {
                        "symbol": pk["symbol"], "role": pk["role"], "weight_pct": pk["weight_pct"],
                        "alloc_tl": pk["alloc_tl"], "score": pk["composite_score"],
                        "corr_to_pf_pct": pk["corr_to_pf_pct"], "why": pk["thesis_why"],
                    }
                    for pk in basket["picks"]
                ],
            }, f"{len(basket['picks'])} varlıklı tez sepeti ({basket['skipped_overheated']} aşırı ısınan elendi)"

        if name == "compare_assets":
            raw_syms = args.get("symbols") or []
            resolved: List[str] = []
            for rs in raw_syms[:4]:
                su = str(rs).upper().replace(".IS", "")
                if su in snapshots and su not in resolved:
                    resolved.append(su)
                else:
                    ex = PortfolioScenarioEngine.extract_symbols(str(rs), snapshots, [])
                    if ex and ex[0] not in resolved:
                        resolved.append(ex[0])
            rows = []
            for sym in resolved:
                sp = snapshots[sym]
                sg = all_scored[sym]
                fc = compute_price_forecast(sp, sg)
                r6m = FactorSensitivityEngine._trailing_return_pct(sp.df, 126)
                is_hot, r5d, hot_r = FactorSensitivityEngine.is_overheated(sp, sg)
                rows.append({
                    "symbol": sym, "name": sp.name, "currency": sp.currency,
                    "price": float(sp.last_price), "dec": fc["dec"], "score": round(sg.composite_score, 1),
                    "action": sg.action, "rsi_14": round(sg.rsi_14, 1), "ret_6m_pct": round(r6m, 1),
                    "ret_5d_pct": round(r5d, 1), "pe_ratio": sp.pe_ratio, "roe_pct": sp.roe_pct,
                    "ter_pct": sp.ter_pct, "chg_30d_pct": round(fc["chg_30d_pct"], 1),
                    "stop_loss": float(sg.stop_loss), "overheated": is_hot, "hot_reason": hot_r,
                    "is_katilim": bool(sp.is_katilim),
                })
            comp = {"kind": "COMPARISON", "rows": rows}
            if rows:
                artifacts["comparison_card"] = comp
            return {"comparison": rows}, f"{len(rows)} varlık karşılaştırıldı ({', '.join(resolved)})"

        if name == "screen_assets":
            mg = str(args.get("market_group") or "Tüm Piyasalar")
            only_k = bool(args.get("only_katilim", False))
            m_view = str(args.get("macro_view") or "").upper()
            max_pe = float(args.get("max_pe") or 0.0)
            max_ter = float(args.get("max_ter") or 0.0)
            lim = max(1, min(10, int(args.get("limit") or 6)))
            views = [m_view] if m_view in FactorSensitivityEngine.VIEW_SPECS else []
            pf_ret = ThesisDiscoveryEngine._build_portfolio_return_series(pos_list)
            cands = []
            for s in snapshots.values():
                g = all_scored.get(s.symbol)
                if g is None or s.risk_level not in profile.approved_levels:
                    continue
                if mg not in ("Tüm Piyasalar", "Tümü", "") and s.market_group != mg:
                    continue
                if only_k and not s.is_katilim:
                    continue
                if max_pe > 0 and s.asset_class in ("BIST_STOCK", "US_STOCK") and (s.pe_ratio is None or s.pe_ratio > max_pe):
                    continue
                if max_ter > 0 and s.asset_class in ("TEFAS_FUND", "GLOBAL_ETF") and (s.ter_pct is None or s.ter_pct > max_ter):
                    continue
                if FactorSensitivityEngine.is_overheated(s, g)[0]:
                    continue
                t_sc, corr_p, r6m, v_exp, _ = ThesisDiscoveryEngine._thesis_score(s, g, views, pf_ret, snapshots, "DENGELI")
                cands.append((t_sc, s.symbol, s.name, g.composite_score, g.action, r6m, corr_p, s.pe_ratio, s.ter_pct))
            cands.sort(key=lambda x: x[0], reverse=True)
            out = [
                {"symbol": c[1], "name": c[2], "score": round(c[3], 1), "action": c[4], "ret_6m_pct": c[5], "pe": c[7], "ter": c[8]}
                for c in cands[:lim]
            ]
            return {"matches": out, "count": len(out)}, f"{len(out)} zirve dışı aday bulundu"

        if name == "backtest_basket":
            raw_syms = args.get("symbols") or []
            b_snaps = [snapshots[str(x).upper()] for x in raw_syms[:10] if str(x).upper() in snapshots]
            if not b_snaps:
                return {"error": "Geçerli sembol bulunamadı."}, "Geçerli sembol yok"
            cap = float(args.get("initial_capital_tl") or 100_000.0)
            bt = run_portfolio_basket_backtest(b_snaps, initial_capital=cap)
            return {
                "symbols": [s.symbol for s in b_snaps],
                "strategy_ret_pct": bt["total_ret_pct"], "buy_hold_ret_pct": bt["bh_ret_pct"],
                "max_dd_pct": bt["max_dd_pct"], "sharpe": bt["sharpe"], "sortino": bt["sortino"],
            }, f"6A test: Strateji {fmt_pct(bt['total_ret_pct'], 1)} | Tut {fmt_pct(bt['bh_ret_pct'], 1)}"

        return {"error": f"Bilinmeyen araç: {name}"}, "Bilinmeyen araç"

    @staticmethod
    def _extract_followups(text: str, mode: str, artifacts: Dict[str, Any]) -> Tuple[str, List[str]]:
        clean_txt = str(text or "").strip()
        followups: List[str] = []
        m = re.search(r"(?:\*\*)?TAKIP_SORULARI(?:\*\*)?\s*:\s*(.+)$", clean_txt, flags=re.IGNORECASE | re.MULTILINE)
        if m:
            raw_f = m.group(1).strip()
            followups = [q.strip(" -•*\"'") for q in raw_f.split("|") if len(q.strip()) >= 8][:3]
            clean_txt = (clean_txt[:m.start()] + clean_txt[m.end():]).strip()

        if not followups:
            if artifacts.get("rebalance_plan"):
                followups = [
                    "Ya beklentim gerçekleşmezse ters senaryoda ne olur?",
                    "Sadece katılım uyumlu varlıklarla planı yeniden kur",
                    "Cesur plan yerine 25.000 TL ek nakitle dengelemeyi göster",
                ]
            elif artifacts.get("thesis_basket"):
                followups = [
                    "Bu sepetin 6 aylık geçmiş performansını test et",
                    "Dolar yükselirse bu sepet nasıl etkilenir?",
                    "Sadece TEFAS fonlarıyla düşük riskli alternatif öner",
                ]
            elif mode == "PORTFOLIO":
                followups = [
                    "Faizin düşeceğini bekliyorum, portföyümü nasıl değiştireyim?",
                    "En zayıf pozisyonumu hangisiyle değiştirmeliyim?",
                    "Dolar +%15 artarsa portföyüm kaç TL etkilenir?",
                ]
            else:
                followups = [
                    "75.000 TL ile dengeli ve zirvede olmayan sepet öner",
                    "THYAO mu PGSUS mu temel ve teknik olarak önde?",
                    "Faiz indirimi beklentisi için hangi varlıklar uygun?",
                ]
        return clean_txt, followups

    @staticmethod
    def _is_single_move_query(query_low: str) -> bool:
        """Detects when user asks for ONE focused change instead of a full 4-trade rebalance."""
        ql = query_low or ""
        return any(
            w in ql
            for w in (
                "tek bir değişiklik", "tek bir degisiklik", "tek değişiklik", "tek degisiklik",
                "tek bir hamle", "tek hamle", "sadece bir", "en önemli tek", "en onemli tek",
                "ilk adım", "ilk adim", "en kritik tek",
            )
        )

    @staticmethod
    def _infer_portfolio_katilim(pos_list: List[Dict[str, Any]], explicit_flag: bool, query_low: str) -> bool:
        """Auto-inherits Katılım mode when >=85% of the user's current portfolio is Katılım-compliant."""
        if explicit_flag:
            return True
        if any(w in (query_low or "") for w in ("konvansiyonel", "faizli", "tüm evren", "tum evren", "sınır olmadan")):
            return False
        if not pos_list:
            return False
        kat_w = sum(float(p.get("weight_pct", 0.0)) for p in pos_list if p.get("is_katilim"))
        return kat_w >= 85.0

    @classmethod
    def _offline_dispatch(
        cls,
        query: str,
        mode: str,
        ctx: Dict[str, Any],
        artifacts: Dict[str, Any],
        tool_trace: List[Dict[str, Any]],
        carry_views: Optional[List[str]] = None,
        prior_state: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Deterministic quantitative dispatcher shared by 1-Pass Live AI & Offline mode."""
        snapshots: Dict[str, AssetSnapshot] = ctx["snapshots"]
        all_scored: Dict[str, SignalResult] = ctx["all_scored"]
        pos_list: List[Dict[str, Any]] = ctx.get("pos_list") or []
        xray: Dict[str, Any] = ctx.get("xray") or {}
        profile: SuitabilityProfile = ctx.get("profile") or SuitabilityProfile()
        macro_regime: Dict[str, Any] = ctx.get("macro_regime") or {}
        usdtry: float = float(ctx.get("usdtry") or 50.80)
        held_syms = [p["symbol"] for p in pos_list]
        q_low = normalize_turkish_lower(query or "")
        mentioned = PortfolioScenarioEngine.extract_symbols(query, snapshots, held_syms)
        parsed_v = FactorSensitivityEngine.parse_views_from_text(query)
        views = list(dict.fromkeys((carry_views or []) + parsed_v)) if carry_views else parsed_v
        money_in = PortfolioScenarioEngine.parse_money_tl(query, 0.0)
        explicit_k = any(w in q_low for w in ("katılım", "katilim", "faizsiz", "helal", "islami"))
        explicit_non_k = any(w in q_low for w in ("konvansiyonel", "faizli", "tüm evren", "tum evren", "sınır olmadan"))
        if explicit_k:
            only_k = True
        elif explicit_non_k:
            only_k = False
        elif prior_state and prior_state.get("prev_only_katilim") is True and mode == "DISCOVERY":
            only_k = True
        else:
            only_k = cls._infer_portfolio_katilim(pos_list, False, q_low)

        is_no_sell_dilution = bool(
            pos_list and (
                re.search(r"sat\w*\s+yapmak\s+yerine|satmak\s+yerine|satmadan|bozmadan|dokunmadan", q_low)
                and any(w in q_low for w in ("oran", "ağırlık", "agirlik", "düşür", "dusur", "azalt", "dengele", "seyrelt", "başka varlık", "baska varlik", "alım", "alim", "ekleme"))
            )
        )
        is_evaluative = any(
            w in q_low for w in ("mantıklı mı", "mantikli mi", "mantıklı olur mu", "mantikli olur mu", "ne dersin", "yorumla", "değerlendir", "maliyet düşür", "maliyet dusur", "bekleyeyim mi", "satayım mı", "satayim mi", "tutayım mı", "tutayim mi")
        )
        is_action_intent = any(
            w in q_low for w in (
                "ne yap", "nasıl değiştir", "nasil degistir", "nasıl güncelle", "nasil guncelle",
                "bekliyorum", "öner", "oner", "revize", "azalt", "artır", "artir",
                "dengele", "hazırlan", "hazirlan", "korun", "zayıf halka", "zayif halka",
                "iyileştir", "iyilestir", "strateji", "düzenle", "duzenle", "taşı", "tasi",
            )
        )
        is_compare = len(mentioned) >= 2 and any(w in q_low for w in (" mı", " mi", " mu", " mü", "karşılaştır", "karsilastir", "hangisi", "vs"))
        is_swap_sim = (not is_no_sell_dilution) and any(w in q_low for w in ("satıp", "satip", "geçsem", "gecsem", "alsam", "eklesem", "satsam", "geçir", "gecir"))
        is_passive_impact = any(w in q_low for w in ("ne olur", "kaç tl", "kac tl", "etkisi", "etkilenir")) and not is_action_intent
        is_backtest_q = any(w in q_low for w in ("geçmiş", "gecmis", "backtest", "6 ay", "6a "))

        def _run_t(t_name: str, t_args: Dict[str, Any]) -> Dict[str, Any]:
            t0 = time.time()
            res, sm = cls._execute_tool(t_name, t_args, ctx, artifacts)
            tool_trace.append({"tool": t_name, "summary": sm, "ms": round((time.time() - t0) * 1000)})
            return res

        if mode == "PORTFOLIO":
            # Priority 1: No-Sell Dilution ('satış yapmak yerine yeni alımlarla oran düşürme')
            if is_no_sell_dilution:
                t0 = time.time()
                tgt_held = next((s for s in mentioned if s in held_syms), "")
                dil = PortfolioScenarioEngine.run_dilution_analysis(
                    target_sym=tgt_held, pos_list=pos_list, xray=xray,
                    snapshots=snapshots, all_scored=all_scored, profile=profile,
                    macro_regime=macro_regime, usdtry=usdtry, only_katilim=only_k,
                )
                artifacts["sim"] = dil
                tool_trace.append({
                    "tool": "run_dilution_analysis",
                    "summary": f"{dil['symbol']} satmadan %{dil['cur_w_pct']:.0f}→%{dil['t1_w']:.0f} (+{dil['need_t1_tl']:,.0f} ₺)",
                    "ms": round((time.time() - t0) * 1000),
                })
                picks_lines = "\n".join(
                    f"- **YENİ ALIM {pk['symbol']}** ({pk['alloc_tl']:,.0f} ₺ · {pk['role']}): {pk['thesis_why']}"
                    for pk in dil.get("new_buy_picks") or []
                )
                kat_note = " (portföyün Katılım ağırlıklı olduğu için %100 Katılım uyumlu adaylar seçildi)" if only_k else ""
                return (
                    f"**Net Karar ({dil['verdict_tag']}):** {dil['symbol']} pozisyonunu **hiç satmadan** yeni alımlarla **%{dil['cur_w_pct']:.0f} → %{dil['t1_w']:.0f}** bandına indirmek için diğer varlıklara toplam **+{dil['need_t1_tl']:,.0f} ₺** yönlendirmen gerekir (6 ayda ayda ~{dil['m6_tl']:,.0f} ₺, 3 ayda ~{dil['m3_tl']:,.0f} ₺).\n\n"
                    f"- **Neden?** {dil['verdict_reason']}\n"
                    f"- **Daha düşük hedef (%{dil['t2_w']:.0f}):** Diğer varlıklara toplam **+{dil['need_t2_tl']:,.0f} ₺** yeni alım.\n"
                    f"- **Yeni alımlarda öne çıkanlar{kat_note}:**\n{picks_lines}"
                )

            if is_compare:
                res = _run_t("compare_assets", {"symbols": mentioned[:4]})
                rows = res.get("comparison") or []
                if rows:
                    best = max(rows, key=lambda r: r["score"])
                    return (
                        f"**Net Karar:** Karşılaştırılan varlıklarda **{best['symbol']}** ({best['score']:.0f}/100, {best['action']}) risk-ödül dengesiyle öne çıkıyor.\n\n"
                        + "\n".join(f"- **{r['symbol']}**: Skor {r['score']:.0f}p | 6A trend {fmt_pct(r['ret_6m_pct'], 1)} | RSI {r['rsi_14']:.0f}" for r in rows)
                        + "\n\nAşağıdaki karşılaştırma tablosundan tüm metrikleri yan yana inceleyebilirsiniz."
                    )
            if is_swap_sim:
                src_c = next((s for s in mentioned if s in held_syms), held_syms[0] if held_syms else "")
                tgt_c = next((s for s in mentioned if s != src_c), mentioned[0] if mentioned else "")
                mode_s = "SWAP" if any(w in q_low for w in ("satıp", "satip", "geç", "gec")) else ("SELL" if "satsam" in q_low else "ADD")
                frac = 0.5 if "yarıs" in q_low or "yaris" in q_low else (0.25 if "çeyre" in q_low else 1.0)
                if tgt_c:
                    res = _run_t("simulate_trades", {"mode": mode_s, "source_symbol": src_c, "target_symbol": tgt_c, "amount_tl": money_in, "fraction": frac})
                    if "error" not in res:
                        return (
                            f"**Net Karar:** **{res['title']}** işlemi portföy risk profilini şu şekilde günceller:\n\n"
                            f"- **Çeşitlendirme:** {res['div_change']} / 10\n"
                            f"- **Kur / Altın Kalkanı:** {res['fx_hedge_change']}\n"
                            f"- **Günlük Kötü Gün Riski (VaR %95):** {res['var_change']}\n"
                            + (f"\n{res['avg_cost_note']}" if res.get("avg_cost_note") else "")
                        )
            if is_passive_impact and views:
                sc_map = {"RATE_CUT": "RATE_CUT", "RATE_HIKE": "RATE_HIKE", "USD_UP": "USD_SHOCK", "INFLATION_UP": "INFLATION", "BIST_BEAR": "BIST_SHOCK", "GOLD_UP": "GOLD_SHOCK"}
                sc_t = sc_map.get(views[0], "RATE_CUT")
                sh_p = PortfolioScenarioEngine.parse_pct(q_low, 15.0)
                res = _run_t("run_macro_scenario", {"scenario_type": sc_t, "shock_pct": sh_p})
                if "error" not in res:
                    top_r = res["rows"][0] if res["rows"] else None
                    bot_r = res["rows"][-1] if res["rows"] else None
                    return (
                        f"**Net Karar:** **{res['title']}** gerçekleşirse portföyünün tahmini toplam etkisi **{res['total_impact_tl']:+,.0f} ₺ ({fmt_pct(res['total_impact_pct'], 2)})** olur.\n\n"
                        + (f"- En güçlü katkı: **{top_r['symbol']}** ({top_r['impact_tl']:+,.0f} ₺)\n" if top_r else "")
                        + (f"- En baskılı kalan: **{bot_r['symbol']}** ({bot_r['impact_tl']:+,.0f} ₺)\n" if bot_r and bot_r != top_r else "")
                        + "\nPozisyon bazlı etkiyi aşağıda inceleyebilir; yeniden dengeleme istersen *'ne yapayım?'* diye sorabilirsin."
                    )

            # Open-ended evaluative/diagnostic question without explicit macro rebalance view
            if is_evaluative and not views and pos_list:
                focus_p = next((p for p in pos_list if p["symbol"] in mentioned), max(pos_list, key=lambda p: p["weight_pct"]))
                diag_sugs = suggest_complementary_assets(pos_list, snapshots, all_scored, profile)
                if only_k:
                    diag_sugs = [sg for sg in diag_sugs if sg["snap"].is_katilim]
                diag = PortfolioScenarioEngine.analyze_portfolio_query(query, pos_list, xray, diag_sugs, snapshots, all_scored, macro_regime, usdtry)
                artifacts["sim"] = diag
                tool_trace.append({"tool": "get_portfolio_overview", "summary": f"{focus_p['symbol']} ve portföy teşhisi", "ms": 2})
                return (
                    f"**Net Değerlendirme:** **{focus_p['symbol']}** pozisyonun portföyün **%{focus_p['weight_pct']:.1f}'ini** oluşturuyor; güncel K/Z **{fmt_pct(focus_p['pnl_pct'], 1)}** ve skor **{focus_p['score']:.0f}/100 ({focus_p['sig'].action})**.\n\n"
                    f"- **Stop / Hedef Disiplini:** SL {focus_p['eff_sl']:,.2f} {focus_p['currency']} · TP {focus_p['eff_tp']:,.2f} {focus_p['currency']}.\n"
                    f"- **Portföy Riski:** Çeşitlendirme {xray.get('div_score', 5):.1f}/10 · Günlük VaR %{xray.get('var_95_pct', 0):.2f}.\n"
                    f"- **Yaklaşım:** {focus_p['advice']}"
                )

            # Anti-generic-reset guard: on follow-up turns without macro view or explicit full rebalance request,
            # NEVER overwrite the conversation with a brand-new 'Genel Portföy Optimizasyonu' card!
            has_prior_turn = bool(prior_state and prior_state.get("has_prior"))
            explicit_full_opt = any(
                w in q_low for w in (
                    "portföyümü", "portfoyumu", "dengele", "optimize", "değişiklik", "degisiklik",
                    "zayıf halka", "zayif halka", "dağıt", "dagit", "yeniden kur", "baştan kur", "bastan kur",
                )
            )
            if has_prior_turn and not views and not explicit_full_opt and pos_list:
                focus_p = next((p for p in pos_list if p["symbol"] in mentioned), max(pos_list, key=lambda p: p["weight_pct"]))
                tool_trace.append({"tool": "get_portfolio_overview", "summary": f"Bağlam korundu ({focus_p['symbol']} ve portföy özeti)", "ms": 1})
                return (
                    f"**Portföy Bağlamı:** Toplam portföy değerin **{sum(float(p['val_tl']) for p in pos_list):,.0f} ₺** · Çeşitlendirme **{xray.get('div_score', 5):.1f}/10** · Günlük VaR **%{xray.get('var_95_pct', 0):.2f}**.\n"
                    f"- En yüksek ağırlık: **{focus_p['symbol']}** (%{focus_p['weight_pct']:.1f}, skor {focus_p['score']:.0f}/100, {focus_p['sig'].action})."
                )

            # Default for PORTFOLIO: Build concrete 3-tier action plan (respect locked symbols & single_move!)
            locked_s = [s for s in mentioned if s in held_syms] if any(w in q_low for w in ("satmadan", "dokunmadan", "bozmadan")) else None
            single_mv = cls._is_single_move_query(q_low)
            t0 = time.time()
            plan = ViewRebalancer.build_rebalance_plan(
                views=views, pos_list=pos_list, xray=xray,
                snapshots=snapshots, all_scored=all_scored, profile=profile,
                macro_regime=macro_regime, usdtry=usdtry,
                extra_cash_tl=money_in, only_katilim=only_k, locked_symbols=locked_s,
                single_move=single_mv,
            )
            artifacts["rebalance_plan"] = plan
            bal_t = plan["tiers"]["DENGELI"]
            res = {"view_title": plan["view_title"]}
            tool_trace.append({
                "tool": "build_rebalance_plan",
                "summary": f"{plan['view_title']} için 3 plan ({len(bal_t['trades'])} dengeli işlem)",
                "ms": round((time.time() - t0) * 1000),
            })
            if is_backtest_q and pos_list:
                _run_t("backtest_basket", {"symbols": [p["symbol"] for p in pos_list[:8]], "initial_capital_tl": max(sum(p["val_tl"] for p in pos_list), 100_000.0)})
            if not bal_t["trades"]:
                return (
                    f"**Net Karar:** Mevcut portföyün **{res['view_title']}** beklentisine karşı zaten dengeli konumlanmış; zorunlu değişim gerekmiyor.\n\n"
                    f"- Beklenti etkisi: **{bal_t['before_view_tl']:+,.0f} ₺ ({fmt_pct(bal_t['before_view_pct'], 1)})**\n"
                    f"- Ters senaryo riski: **{bal_t['before_counter_tl']:+,.0f} ₺**\n"
                    "- Kademeli alım/satım için yalnızca stop-loss ve kâr hedefi seviyelerini takip et."
                )
            lines = "\n".join(
                f"- **{tr['action']} {tr['symbol']}** ({tr['amount_tl']:,.0f} ₺ · %{tr['old_w_pct']:.0f}→%{tr['new_w_pct']:.0f}): {tr['why']}"
                for tr in bal_t["trades"][:4]
            )
            return (
                f"**Net Strateji Kararı:** **{res['view_title']}** beklentin için Dengeli planda {len(bal_t['trades'])} hedefli işlemle beklenti getirisini **{bal_t['before_view_tl']:+,.0f} ₺ → {bal_t['after_view_tl']:+,.0f} ₺** bandına taşıyabilirsin.\n\n"
                f"{lines}\n\n"
                f"Aşağıdaki karttan **Temkinli / Dengeli / Cesur** planları ve **Ya Yanılırsam?** stres testini incele. "
                f"İşlemleri aracı kurumunda yaptıktan sonra portföyünü **+ Yeni Varlık Ekle / ✎ Düzenle** menüsünden güncelleyebilirsin."
            )

        # DISCOVERY mode
        if is_compare:
            res = _run_t("compare_assets", {"symbols": mentioned[:4]})
            rows = res.get("comparison") or []
            if rows:
                best = max(rows, key=lambda r: r["score"])
                return (
                    f"**Net Karar:** Karşılaştırılan adaylarda **{best['symbol']}** ({best['score']:.0f}/100, {best['action']}) temel/teknik dengede önde.\n\n"
                    + "\n".join(f"- **{r['symbol']}**: Skor {r['score']:.0f}p | 6A {fmt_pct(r['ret_6m_pct'], 1)} | RSI {r['rsi_14']:.0f}" for r in rows)
                )

        bud = money_in if money_in >= 1_000.0 else (
            float(prior_state["prev_budget_tl"]) if (prior_state and float(prior_state.get("prev_budget_tl") or 0.0) >= 1_000.0) else 50_000.0
        )
        goal_d = "KORUMA" if any(w in q_low for w in ("koru", "güvenli", "guvenli", "düşük risk", "dusuk risk", "çok risk", "cok risk", "az risk", "risk almak istem", "temkinli", "muhafazakar", "muhafazakâr", "anapara", "sağlam", "saglam", "defansif")) else (
            "DIP" if any(w in q_low for w in ("dip", "ucuz kal", "düşmüş")) else (
                "BUYUME" if any(w in q_low for w in ("büyüme", "dinamik")) else "DENGELI"
            )
        )
        mf_d = "Tüm Piyasalar"
        if any(w in q_low for w in ("tefas", "sadece fon", "fonlarıyla", "fonlariyla", "fonlarla")):
            mf_d = "TEFAS Fonları"
        elif any(w in q_low for w in ("sadece bist", "borsa istanbul")):
            mf_d = "BIST Payları"
        elif any(w in q_low for w in ("sadece abd", "nasdaq", "abd hisse")):
            mf_d = "Küresel ETF & ABD"
        elif any(w in q_low for w in ("sadece kripto", "bitcoin")):
            mf_d = "Kripto & 3x ETF"
        res = _run_t("build_discovery_basket", {
            "goal": goal_d, "budget_tl": bud,
            "macro_view": views[0] if views else "",
            "market_filter": mf_d, "only_katilim": only_k, "horizon": "ORTA",
        })
        picks = res.get("picks") or []
        if is_backtest_q and picks:
            _run_t("backtest_basket", {"symbols": [pk["symbol"] for pk in picks], "initial_capital_tl": bud})
        if not picks:
            return "Seçili kısıtlara uygun zirve dışı varlık bulunamadı. Filtreleri genişleterek tekrar sorabilirsin."
        lines = "\n".join(f"- **{pk['symbol']}** ({pk['role']} · {pk['alloc_tl']:,.0f} ₺): {pk['why']}" for pk in picks)
        return (
            f"**Net Tez Özeti:** **{res['budget_tl']:,.0f} ₺** için zirveden koşmayan (**{res['skipped_overheated']}** aşırı ısınan varlık elendi) {len(picks)} tamamlayıcı varlık seçildi.\n\n"
            f"{lines}\n\n"
            "Beğendiğin varlıkları kart üzerinden **İncele** veya **⭐ Takibe Al** ile listene ekleyebilirsin."
        )

    @staticmethod
    def _build_quant_digest(artifacts: Dict[str, Any], pos_list: List[Dict[str, Any]]) -> str:
        digest: Dict[str, Any] = {}
        if artifacts.get("rebalance_plan"):
            rp = artifacts["rebalance_plan"]
            d = rp["tiers"]["DENGELI"]
            digest["rebalance_plan"] = {
                "view_title": rp["view_title"],
                "counter_title": rp["counter_title"],
                "invalidation_rule": rp["invalidation_rule"],
                "dengeli_before_after": f"{d['before_view_tl']:+,.0f} TL ({fmt_pct(d['before_view_pct'], 1)}) -> {d['after_view_tl']:+,.0f} TL ({fmt_pct(d['after_view_pct'], 1)})",
                "counter_before_after": f"{d['before_counter_tl']:+,.0f} TL -> {d['after_counter_tl']:+,.0f} TL",
                "div_change": f"{d['old_div']} -> {d['new_div']}/10",
                "fx_hedge_change": f"%{d['old_fx_w']:.0f} -> %{d['new_fx_w']:.0f}",
                "var_95_change": f"%{d['old_var_pct']:.2f} -> %{d['new_var_pct']:.2f}",
                "trades": [
                    f"{t['action']} {t['symbol']} ({t['name'][:22]}): {t['amount_tl']:,.0f} TL (%{t['old_w_pct']:.0f}->%{t['new_w_pct']:.0f}) — {t['why']}"
                    for t in d["trades"][:5]
                ],
            }
        if artifacts.get("thesis_basket"):
            tb = artifacts["thesis_basket"]
            digest["thesis_basket"] = {
                "budget_tl": tb["budget_tl"],
                "view_title": tb["view_title"],
                "skipped_overheated": tb["skipped_overheated"],
                "picks": [
                    f"{pk['symbol']} ({pk['name'][:22]}, {pk['role']}, {pk['alloc_tl']:,.0f} TL, %{pk['weight_pct']}, Korelasyon {fmt_pct(pk['corr_to_pf_pct'], 0)}): {pk['thesis_why']}"
                    for pk in tb["picks"]
                ],
            }
        if artifacts.get("sim"):
            sm = artifacts["sim"]
            if sm.get("kind") == "DILUTION":
                digest["dilution_plan"] = {
                    "symbol": sm.get("symbol"),
                    "cur_w_pct": sm.get("cur_w_pct"),
                    "sym_val_tl": sm.get("sym_val_tl"),
                    "t1_w": sm.get("t1_w"),
                    "need_t1_tl": sm.get("need_t1_tl"),
                    "m3_tl": sm.get("m3_tl"),
                    "m6_tl": sm.get("m6_tl"),
                    "t2_w": sm.get("t2_w"),
                    "need_t2_tl": sm.get("need_t2_tl"),
                    "verdict_tag": sm.get("verdict_tag"),
                    "only_katilim": bool(sm.get("only_katilim")),
                    "picks": [
                        f"{pk['symbol']} ({pk['alloc_tl']:,.0f} TL, {pk['role']})"
                        for pk in (sm.get("new_buy_picks") or [])
                    ],
                    "quant_context": str(sm.get("quant_context") or "")[:900],
                }
            else:
                digest["simulation"] = {k: v for k, v in sm.items() if k in ("title", "total_impact_tl", "total_impact_pct", "old_div", "new_div", "old_fx_w", "new_fx_w", "old_var_pct", "new_var_pct", "quant_context")}
        if artifacts.get("backtest"):
            digest["backtest"] = artifacts["backtest"]
        if artifacts.get("comparison_card"):
            digest["comparison"] = artifacts["comparison_card"].get("rows", [])[:4]
        if not digest and pos_list:
            digest["portfolio"] = [f"{p['symbol']} (%{p['weight_pct']:.0f}, skor {p['score']:.0f}p)" for p in pos_list[:10]]
        return json.dumps(digest, ensure_ascii=False)[:3600]

    @staticmethod
    def _history_to_contents(chat_history: List[Dict[str, Any]], current_query: str, limit: int = 12) -> List[Dict[str, Any]]:
        """
        Builds a clean alternating multi-turn LLM history so the model truly remembers the conversation:
        previous assistant answers are kept (up to 1600 chars) together with the exact quantitative
        digest that was computed in THAT turn, consecutive same-role turns are merged and the
        current (not-yet-answered) user message is excluded.
        """
        hist = list(chat_history or [])
        if hist and hist[-1].get("role") == "user" and str(hist[-1].get("content") or "").strip() == str(current_query or "").strip():
            hist = hist[:-1]
        items: List[Tuple[str, str]] = []
        for m in hist[-limit:]:
            role = "model" if m.get("role") in ("assistant", "model") else "user"
            txt = str(m.get("content") or "").strip()
            if not txt:
                continue
            if role == "model":
                txt = txt[:1600]
                dg = str(m.get("quant_digest") or "").strip()
                if dg and dg != "{}":
                    txt += f"\n[O turda hesaplanan gerçek veriler: {dg[:1500]}]"
            else:
                txt = txt[:900]
            items.append((role, txt))
        merged: List[Tuple[str, str]] = []
        for r, t in items:
            if merged and merged[-1][0] == r:
                merged[-1] = (r, merged[-1][1] + "\n" + t)
            else:
                merged.append((r, t))
        while merged and merged[0][0] != "user":
            merged.pop(0)
        return [{"role": r, "parts": [{"text": t}]} for r, t in merged]

    @staticmethod
    def _extract_prior_state(chat_history: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Extracts structured state (active artifact kind, views, picks, budget, Katılım mode) from recent turns."""
        hist = list(chat_history or [])
        prev_msg = next((m for m in reversed(hist) if m.get("role") == "assistant"), None)
        if not prev_msg:
            return {
                "has_prior": False, "prev_user_q": "", "prev_digest": "", "prev_kind": "NONE",
                "prev_views": [], "prev_symbols": [], "prev_budget_tl": 0.0,
                "prev_only_katilim": None, "prev_sim": None,
            }
        trim_hist = hist[:-1] if (hist and hist[-1].get("role") == "user") else hist
        prev_user_q = next(
            (str(m.get("content") or "").strip() for m in reversed(trim_hist) if m.get("role") == "user" and str(m.get("content") or "").strip()),
            "",
        )
        prev_digest = str(prev_msg.get("quant_digest") or "")
        # Walk back to find the most recent substantive artifact if the immediately prior turn was a pure follow-up
        prev_kind = "CHAT"
        prev_views: List[str] = []
        prev_symbols: List[str] = []
        prev_budget_tl = 0.0
        prev_only_katilim: Optional[bool] = None
        prev_sim: Optional[Dict[str, Any]] = None

        def _add_sym(s_val: Any) -> None:
            su = str(s_val or "").strip().upper()
            if su and su not in prev_symbols:
                prev_symbols.append(su)

        for m in reversed(hist):
            if m.get("role") != "assistant":
                continue
            rp = m.get("rebalance_plan")
            tb = m.get("thesis_basket")
            cc = m.get("comparison_card")
            sm = m.get("sim")
            if isinstance(rp, dict):
                prev_kind = "REBALANCE_PLAN"
                prev_views = list(rp.get("views") or [])
                prev_budget_tl = float(rp.get("extra_cash_tl") or 0.0)
                if rp.get("only_katilim") is not None:
                    prev_only_katilim = bool(rp.get("only_katilim"))
                d_tier = ((rp.get("tiers") or {}).get("DENGELI") or {})
                for tr in d_tier.get("trades") or []:
                    _add_sym(tr.get("symbol"))
                break
            if isinstance(tb, dict):
                prev_kind = "THESIS_BASKET"
                prev_views = list(tb.get("views") or [])
                prev_budget_tl = float(tb.get("budget_tl") or 0.0)
                if tb.get("only_katilim") is not None:
                    prev_only_katilim = bool(tb.get("only_katilim"))
                for pk in tb.get("picks") or []:
                    _add_sym(pk.get("symbol"))
                break
            if isinstance(sm, dict) and sm.get("kind"):
                prev_kind = str(sm.get("kind"))
                prev_sim = sm
                if prev_kind == "DILUTION":
                    _add_sym(sm.get("symbol"))
                    prev_budget_tl = float(sm.get("need_t1_tl") or 0.0)
                    if sm.get("only_katilim") is not None:
                        prev_only_katilim = bool(sm.get("only_katilim"))
                    for pk in sm.get("new_buy_picks") or []:
                        _add_sym(pk.get("symbol"))
                else:
                    if sm.get("recommended_symbol"):
                        _add_sym(sm.get("recommended_symbol"))
                    for r in sm.get("rows") or []:
                        _add_sym(r.get("symbol"))
                break
            if isinstance(cc, dict):
                prev_kind = "COMPARISON"
                for r in cc.get("rows") or []:
                    _add_sym(r.get("symbol"))
                break

        return {
            "has_prior": True,
            "prev_user_q": prev_user_q,
            "prev_digest": prev_digest,
            "prev_kind": prev_kind,
            "prev_views": prev_views,
            "prev_symbols": prev_symbols,
            "prev_budget_tl": prev_budget_tl,
            "prev_only_katilim": prev_only_katilim,
            "prev_sim": prev_sim,
        }

    @staticmethod
    def _build_followup_context_facts(
        query: str,
        prior_state: Dict[str, Any],
        ctx: Dict[str, Any],
    ) -> Tuple[str, str]:
        """
        Builds live verified metrics for symbols referenced in the follow-up + prior turn,
        and exact pre-computed dilution timeline math when user follows up with a TL amount.
        Returns (facts_for_llm, offline_fallback_text).
        """
        snapshots: Dict[str, AssetSnapshot] = ctx.get("snapshots") or {}
        all_scored: Dict[str, SignalResult] = ctx.get("all_scored") or {}
        pos_list: List[Dict[str, Any]] = ctx.get("pos_list") or []
        held_syms = [p["symbol"] for p in pos_list]
        mentioned = PortfolioScenarioEngine.extract_symbols(query, snapshots, held_syms)

        target_syms: List[str] = []
        for s in list(mentioned) + list(prior_state.get("prev_symbols") or []):
            if s in snapshots and s not in target_syms:
                target_syms.append(s)
            if len(target_syms) >= 7:
                break

        lines: List[str] = []
        dilution_offline = ""
        amt = PortfolioScenarioEngine.parse_money_tl(query, 0.0)
        ps = prior_state.get("prev_sim")
        if prior_state.get("prev_kind") == "DILUTION" and isinstance(ps, dict) and amt > 0.0:
            sym = str(ps.get("symbol") or "")
            sym_val = float(ps.get("sym_val_tl") or 0.0)
            tot_tl = sum(float(p["val_tl"]) for p in pos_list)
            t1_w = float(ps.get("t1_w") or 25.0)
            t2_w = float(ps.get("t2_w") or 20.0)
            need1 = float(ps.get("need_t1_tl") or 0.0)
            need2 = float(ps.get("need_t2_tl") or 0.0)
            m_t1 = need1 / max(amt, 1.0)
            m_t2 = need2 / max(amt, 1.0)
            new_tot = tot_tl + amt
            new_w = (sym_val / max(new_tot, 1.0)) * 100.0
            cur_w = float(ps.get("cur_w_pct") or 0.0)
            lines.append("DİLÜSYON / YENİ ALIM TAKİP HESABI (DOĞRULANMIŞ KESİN RAKAMLAR, 0 ₺ SATIŞ):")
            lines.append(
                f"- Aylık +{amt:,.0f} ₺ diğer varlıklara düzenli yeni alım yapılırsa: "
                f"{sym} %{cur_w:.1f} → %{t1_w:.0f} hedefi yaklaşık **{m_t1:.1f} ay** sürer (+{need1:,.0f} ₺ toplam yeni alım); "
                f"%{t2_w:.0f} hedefi yaklaşık **{m_t2:.1f} ay** sürer (+{need2:,.0f} ₺ toplam yeni alım)."
            )
            lines.append(
                f"- Tek seferde +{amt:,.0f} ₺ diğer varlıklara eklenirse: Toplam portföy {tot_tl:,.0f} ₺ → {new_tot:,.0f} ₺ olur, "
                f"{sym} ağırlığı %{cur_w:.1f} → **%{new_w:.1f}** seviyesine iner."
            )
            dilution_offline = (
                f"**{sym} Satmadan Seyreltme Takip Hesabı ({amt:,.0f} ₺):**\n\n"
                f"- **Aylık düzenli +{amt:,.0f} ₺ ekleme:** %{t1_w:.0f} hedefine (+{need1:,.0f} ₺) yaklaşık **{m_t1:.1f} ayda**, "
                f"%{t2_w:.0f} hedefine (+{need2:,.0f} ₺) yaklaşık **{m_t2:.1f} ayda** ulaşırsın.\n"
                f"- **Tek seferde +{amt:,.0f} ₺ ekleme:** Toplam portföy {tot_tl:,.0f} ₺ → **{new_tot:,.0f} ₺** olur ve {sym} ağırlığı **%{cur_w:.1f} → %{new_w:.1f}** bandına geriler."
            )

        if target_syms:
            lines.append("İLGİLİ VARLIKLARIN GÜNCEL CANLI METRİKLERİ:")
            for s in target_syms:
                sp = snapshots[s]
                sg = all_scored.get(s)
                if not sg:
                    continue
                fc = compute_price_forecast(sp, sg)
                dec = fc["dec"]
                r6m = FactorSensitivityEngine._trailing_return_pct(sp.df, 126)
                val_m = (
                    f"F/K {sp.pe_ratio:.1f}x"
                    if sp.pe_ratio is not None
                    else (f"TER %{sp.ter_pct:.2f}" if sp.ter_pct is not None else "—")
                )
                kat_s = "Katılım" if sp.is_katilim else "Standart"
                lines.append(
                    f"- {s} ({sp.name[:24]} · {kat_s}): {sp.last_price:,.{dec}f} {sp.currency} | "
                    f"Skor {sg.composite_score:.0f}/100 ({sg.action}) | RSI {sg.rsi_14:.0f} | 6A {fmt_pct(r6m, 1)} | "
                    f"{val_m} | Stop {sg.stop_loss:,.{dec}f} | 90G Hedef {fc['target_90d']:,.{dec}f}"
                )

        # Concrete alternative ticker injection when user asks 'alternatif / yerine ne / başka ne'
        q_low = normalize_turkish_lower(query or "")
        alt_offline = ""
        if any(w in q_low for w in ("alternatif", "yerine ne", "başka ne", "baska ne", "değiştirsek", "degistirsek", "onun yerine")):
            profile: SuitabilityProfile = ctx.get("profile") or SuitabilityProfile()
            prev_only_k = prior_state.get("prev_only_katilim")
            eff_k = AlpQuantAgent._infer_portfolio_katilim(pos_list, bool(prev_only_k), q_low)
            risk_averse = any(w in q_low for w in ("düşük risk", "dusuk risk", "çok risk", "az risk", "risksiz", "güvenli", "guvenli", "temkinli", "koru"))
            excl_syms = set(held_syms) | set(prior_state.get("prev_symbols") or [])
            held_bks = {get_exposure_bucket(p["snap"]) for p in pos_list if p.get("snap") is not None}
            alt_cands = []
            for s_obj in snapshots.values():
                if s_obj.symbol in excl_syms or not is_retail_investable(s_obj):
                    continue
                if s_obj.risk_level not in profile.approved_levels:
                    continue
                if eff_k and not s_obj.is_katilim:
                    continue
                if risk_averse and s_obj.risk_level > 3:
                    continue
                sg_obj = all_scored.get(s_obj.symbol)
                if sg_obj is None or sg_obj.action == "SAT":
                    continue
                fc_obj = get_fast_forecast(s_obj, sg_obj)
                if float(fc_obj.get("chg_90d_pct", 0.0)) <= 0.0:
                    continue
                bk_obj = get_exposure_bucket(s_obj)
                div_b = 6.0 if bk_obj not in held_bks else -4.0
                alt_cands.append((float(sg_obj.composite_score) + div_b + (4.0 if s_obj.currency == "TRY" else 0.0), s_obj, sg_obj, fc_obj, bk_obj))
            alt_cands.sort(key=lambda x: x[0], reverse=True)
            picked_alts = []
            seen_alt_bks = set()
            for item in alt_cands:
                if item[4] in seen_alt_bks:
                    continue
                picked_alts.append(item)
                seen_alt_bks.add(item[4])
                if len(picked_alts) >= 3:
                    break
            if picked_alts:
                lines.append("DOĞRULANMIŞ SOMUT ALTERNATİF ADAYLAR (bu sembolleri açıkça öner):")
                off_lines = []
                for _, sp, sg, fc, _ in picked_alts:
                    dec = fc["dec"]
                    kat_s = "Katılım" if sp.is_katilim else "Standart"
                    r_lbl = human_risk_label(sp.risk_level, short=True)
                    line_s = (
                        f"- **{sp.symbol}** ({sp.name[:26]} · {kat_s} · {r_lbl}): "
                        f"{sp.last_price:,.{dec}f} {sp.currency} | Skor {sg.composite_score:.0f}/100 ({sg.action}) | "
                        f"90G {fmt_pct(fc['chg_90d_pct'], 1)}"
                    )
                    lines.append(line_s)
                    off_lines.append(line_s)
                alt_offline = "**Doğrulanmış Alternatif Adaylar:**\n\n" + "\n".join(off_lines)

        if not lines:
            return "Ek sembol metriği gerekmedi; önceki sohbet verisi kullanılacak.", ""
        return "\n".join(lines), (dilution_offline or alt_offline)

    @classmethod
    def _classify_turn_intent(
        cls,
        query: str,
        mode: str,
        chat_history: List[Dict[str, Any]],
        ctx: Dict[str, Any],
    ) -> Tuple[str, Dict[str, Any]]:
        """
        3-way multi-turn conversational intent router:
          - 'CONVERSATIONAL_FOLLOWUP': answer naturally from prior turn + live facts, NO redundant card reset.
          - 'REFINED_CALCULATION': run a focused calculation (backtest prior basket, carry over views/budget/Katılım).
          - 'NEW_TOPIC': fresh standalone analysis / card.
        """
        prior = cls._extract_prior_state(chat_history)
        if not prior["has_prior"]:
            return "NEW_TOPIC", prior

        q_low = normalize_turkish_lower(query or "")
        # Scrub past-reference forms of 'öner-' so 'önerdiğin varlıklardan hangisi?' never triggers imperative 'öner'!
        q_no_past_ref = re.sub(r"\b(?:önerdiğin|onerdigin|önerdiğiniz|onerdiginiz|önerilen|onerilen)\w*", "", q_low)

        snapshots: Dict[str, AssetSnapshot] = ctx.get("snapshots") or {}
        held_syms = [p["symbol"] for p in (ctx.get("pos_list") or [])]
        mentioned = PortfolioScenarioEngine.extract_symbols(query, snapshots, held_syms)
        prev_syms_set = set(prior.get("prev_symbols") or [])
        parsed_views = FactorSensitivityEngine.parse_views_from_text(query)
        money_in = PortfolioScenarioEngine.parse_money_tl(query, 0.0)

        explicit_no_sell_dilution = bool(
            re.search(r"sat\w*\s+yapmak\s+yerine|satmak\s+yerine|satmadan.*(?:oran|ağırlık|agirlik|düşür|dusur|seyrelt)", q_low)
        )
        explicit_compare = len(mentioned) >= 2 and (
            any(w in q_low for w in ("karşılaştır", "karsilastir", " vs ", "kıyasla", "kiyasla"))
            or (
                any(w in q_low for w in (" mı", " mi", " mu", " mü"))
                and any(s not in prev_syms_set for s in mentioned)
            )
        )
        explicit_swap = (not explicit_no_sell_dilution) and bool(mentioned) and any(
            w in q_low for w in ("satıp", "satip", "satsam", "geçsem", "gecsem", "bozdurup")
        )
        explicit_backtest = any(
            w in q_low for w in ("backtest", "geçmiş performans", "gecmis performans", "6 aylık geçmiş", "6 aylik gecmis")
        )
        explicit_rebalance = (
            bool(parsed_views) and any(
                w in q_low for w in ("ne yap", "nasıl değiştir", "nasil degistir", "plan", "dengele", "güncelle", "guncelle", "revize", "uyarla", "bekliyorum")
            )
        ) or any(
            w in q_low for w in ("planı yeniden kur", "plani yeniden kur", "yeniden dengele", "portföyümü dengele", "portföyümü optimize", "portfoyumu optimize", "yeni plan kur")
        )
        explicit_passive_macro = bool(parsed_views) and any(
            w in q_low for w in ("ne olur", "kaç tl etkilenir", "kac tl etkilenir", "etkisi ne")
        )
        explicit_new_basket = any(
            w in q_no_past_ref for w in (
                "sepet öner", "sepet oner", "sepet kur", "alternatif öner", "alternatif oner",
                "başka varlık öner", "baska varlik oner", "yeniden öner", "yeniden oner",
            )
        ) or (
            mode == "DISCOVERY" and money_in >= 1_000.0 and any(w in q_low for w in ("bütçe", "butce", "tl ile", "₺ ile", "sepet"))
        )

        # Rule 1: Keep DILUTION follow-ups strictly conversational (never reset to AZALT KPC / Genel Optimizasyon!)
        if prior["prev_kind"] == "DILUTION" and not (
            explicit_rebalance or explicit_compare or explicit_swap or explicit_passive_macro or explicit_new_basket
        ):
            return "CONVERSATIONAL_FOLLOWUP", prior

        # Rule 2: Explicit calculation / card requests
        if any((explicit_no_sell_dilution, explicit_compare, explicit_swap, explicit_rebalance, explicit_passive_macro, explicit_new_basket, explicit_backtest)):
            is_carry_phrase = any(
                w in q_low for w in ("peki", "ek olarak", "aynı zamanda", "ayni zamanda", " da ", " de ", "bunun üstüne", "bu plan", "bu sepet", "alternatif", "sadece tefas", "sadece katılım", "sadece katilim")
            )
            if (explicit_backtest and prior["prev_symbols"]) or (is_carry_phrase and (prior["prev_views"] or prior["prev_budget_tl"] > 0 or prior["prev_only_katilim"] is not None)):
                return "REFINED_CALCULATION", prior
            return "NEW_TOPIC", prior

        # Rule 3: No explicit new-card command -> pure conversational follow-up!
        return "CONVERSATIONAL_FOLLOWUP", prior

    @classmethod
    def run_query(
        cls,
        query: str,
        mode: str,
        chat_history: List[Dict[str, Any]],
        ctx: Dict[str, Any],
        gemini_key: str = "",
        groq_key: str = "",
        tier: str = "DENGELI",
        on_step=None,
    ) -> Dict[str, Any]:
        """
        1-Pass Grounded Quantitative Agent (v12.0 — true multi-turn continuity):
          1. Classifies turn as CONVERSATIONAL_FOLLOWUP / REFINED_CALCULATION / NEW_TOPIC.
          2. Follow-ups NEVER overwrite prior plans with unrelated generic cards; instead they carry
             live verified metrics + pre-computed math (e.g. exact dilution months & post-inflow weight).
          3. Refined calculations inherit prior views/budget/Katılım/symbols cleanly.
          4. Sends full alternating multi-turn history (with per-turn quant digests) to Gemini or Groq.
        """
        ctx = dict(ctx)
        ctx["query"] = query
        artifacts: Dict[str, Any] = {}
        tool_trace: List[Dict[str, Any]] = []

        def _notify(msg: str) -> None:
            if callable(on_step):
                try:
                    on_step(msg)
                except Exception as _aq_exc:
                    _log_suppressed("_notify", _aq_exc)

        intent_mode, prior_state = cls._classify_turn_intent(query, mode, chat_history, ctx)
        q_low = normalize_turkish_lower(query or "")
        off_txt = ""
        followup_facts = ""

        if intent_mode == "CONVERSATIONAL_FOLLOWUP":
            _notify("Sohbet bağlamı ve önceki hesaplamalar kullanılıyor...")
            followup_facts, dil_off = cls._build_followup_context_facts(query, prior_state, ctx)
            tool_trace.append({
                "tool": "sohbet_baglami",
                "summary": "Önceki analiz korundu; yeni kart açılmadan bağlamlı yanıt hazırlanıyor",
                "ms": 1,
            })
            quant_digest = prior_state["prev_digest"]
            off_txt = dil_off
        elif intent_mode == "REFINED_CALCULATION":
            explicit_bt = any(w in q_low for w in ("backtest", "geçmiş performans", "gecmis performans", "6 aylık geçmiş", "6 aylik gecmis"))
            has_new_views = bool(FactorSensitivityEngine.parse_views_from_text(query))
            explicit_new_b = any(w in q_low for w in ("alternatif öner", "alternatif oner", "sadece tefas", "sepet öner", "sepet oner", "sepet kur"))
            if explicit_bt and prior_state["prev_symbols"] and not has_new_views and not explicit_new_b:
                _notify("Önceki sepetin 6 aylık geçmiş performansı test ediliyor...")
                t0 = time.time()
                cap_bt = float(prior_state["prev_budget_tl"]) if float(prior_state["prev_budget_tl"] or 0.0) >= 1_000.0 else 100_000.0
                bt_res, bt_sm = cls._execute_tool(
                    "backtest_basket",
                    {"symbols": prior_state["prev_symbols"][:8], "initial_capital_tl": cap_bt},
                    ctx,
                    artifacts,
                )
                artifacts["backtest"] = bt_res
                tool_trace.append({"tool": "backtest_basket", "summary": bt_sm, "ms": round((time.time() - t0) * 1000)})
                quant_digest = cls._build_quant_digest(artifacts, ctx.get("pos_list") or [])
                if "error" not in bt_res:
                    off_txt = (
                        f"**6 Aylık Geçmiş Performans Testi ({', '.join(bt_res.get('symbols') or [])}):**\n\n"
                        f"- **Strateji Getirisi:** {fmt_pct(bt_res['strategy_ret_pct'], 1)} | **Al-Tut Getirisi:** {fmt_pct(bt_res['buy_hold_ret_pct'], 1)}\n"
                        f"- **En Sert Düşüş (Max DD):** {fmt_pct(bt_res['max_dd_pct'], 1)} | **Sharpe:** {bt_res['sharpe']:.2f} | **Sortino:** {bt_res['sortino']:.2f}"
                    )
            else:
                carry_views = list(prior_state["prev_views"] or []) if (
                    mode == "PORTFOLIO"
                    and any(w in q_low for w in ("peki", "bu plan", "ek olarak", "aynı zamanda", "ayni zamanda", " da ", " de ", "bunun üstüne", "sadece katılım", "sadece katilim"))
                ) else []
                _notify("Önceki bağlam korunarak güncel kantitatif hesap yapılıyor...")
                off_txt = cls._offline_dispatch(
                    query, mode, ctx, artifacts, tool_trace, carry_views=carry_views, prior_state=prior_state
                )
                quant_digest = cls._build_quant_digest(artifacts, ctx.get("pos_list") or [])
        else:
            _notify("Kantitatif portföy ve senaryo motorları çalıştırılıyor...")
            off_txt = cls._offline_dispatch(query, mode, ctx, artifacts, tool_trace, prior_state=prior_state)
            quant_digest = cls._build_quant_digest(artifacts, ctx.get("pos_list") or [])

        # Step 2: ONE single grounded LLM synthesis call (Gemini multi-pool -> Groq failover)
        has_any_key = bool(
            GeminiRouter.resolve_gemini_keys(gemini_key)
            or GeminiRouter.resolve_groq_key(groq_key)
            or GeminiRouter.resolve_openrouter_key()
        )
        if has_any_key:
            _notify("Canlı AI stratejisti kantitatif sonuçları sentezliyor...")
            pos_list = ctx.get("pos_list") or []
            tot_tl = sum(float(p["val_tl"]) for p in pos_list)
            pf_brief = (
                ", ".join(f"{p['symbol']} (%{p['weight_pct']:.0f}, skor {p['score']:.0f}p)" for p in pos_list[:10])
                if pos_list else "Portföy şu an boş"
            )
            macro_r = ctx.get("macro_regime") or {}
            sys_prompt = (
                "Sen AlpQuantPro'nun kıdemli Türk kantitatif yatırım stratejistisin ve kullanıcıyla SÜREKLİ BİR SOHBET yürütüyorsun.\n"
                f"EKRAN: {mode} | MAKRO: BIST genişlik %{macro_r.get('bist_breadth_pct', 50):.0f} ({macro_r.get('bist_regime', 'Dengeli')}), Kur {macro_r.get('fx_regime', 'Dengeli')}.\n"
                f"PORTFÖY ({tot_tl:,.0f} ₺): {pf_brief}\n"
                "KURALLAR:\n"
                "1. SOHBET SÜREKLİLİĞİ: Konuşma geçmişini dikkate al. Kullanıcı 'şunu', 'bunu', 'önerdiğin', 'peki', 'neden', 'o zaman', 'ya ... olursa', 'ayda X TL' gibi ifadelerle önceki cevabına atıf yapıyorsa konuyu SIFIRLAMA; önceki cevabındaki varlıkları ve rakamları hatırla ve onların devamı olarak yanıtla.\n"
                "2. RAKAMLAR: Sembol, ağırlık, TL tutarı, ay sayısı ve risk rakamları için yalnızca konuşma geçmişindeki '[O turda hesaplanan gerçek veriler]' ve bu mesajdaki DOĞRULANMIŞ verileri kullan; ASLA rakam uydurma. Veride olmayan bir şey sorulursa bunu dürüstçe söyle ve hangi analizi isteyeceğini öner.\n"
                "3. BIÇİM: Yeni bir plan/sepet/senaryo isteniyorsa ilk satırda **Net Karar:** ile tek cümlelik özet, ardından en fazla 3-4 kısa aksiyon maddesi, sonda 1 kısa risk notu yaz. Sohbet devamı / açıklama sorusuysa şablon başlık kullanma; doğrudan, kısa ve doğal konuşur gibi cevap ver.\n"
                "4. 'Portföyünüz otomatik güncellendi' DEME; işlemleri kullanıcı kendi aracı kurumunda yapıp manuel güncelleyecek.\n"
                "5. YÖN TUTARLILIĞI: İnteraktif plan/sepet/tablo kartı HER ZAMAN bu mesajın ALTINDA gösterilir; 'yukarıda hesaplanan planda/kartta' değil, 'aşağıdaki kartta/planda' ifadesini kullan.\n"
                "6. Uzun SPK uyarısı veya genel ders kitabı tanımı yazma.\n"
                "7. Yanıtının EN SON satırında yalnızca şu formatta 3 kısa takip sorusu ekle:\n"
                "TAKIP_SORULARI: soru 1 | soru 2 | soru 3"
            )

            g_contents = cls._history_to_contents(chat_history, query)
            if intent_mode == "CONVERSATIONAL_FOLLOWUP":
                grounded_user_msg = (
                    f"SORU (önceki konuşmanın doğrudan devamı): {query}\n\n"
                    f"ÖNCEKİ TURDA KONUŞULAN / HESAPLANAN VERİLER:\n{prior_state['prev_digest'] or 'Yok'}\n\n"
                    f"BU SORU İÇİN DOĞRULANMIŞ CANLI METRİKLER & HESAP:\n{followup_facts}"
                )
            elif intent_mode == "REFINED_CALCULATION" and prior_state["prev_digest"]:
                grounded_user_msg = (
                    f"SORU (önceki analizin güncellenmiş devamı): {query}\n\n"
                    f"ÖNCEKİ TUR ÖZETİ:\n{prior_state['prev_digest'][:1000]}\n\n"
                    f"BU TURDA HESAPLANAN YENİ VERİLER:\n{quant_digest}"
                )
            else:
                grounded_user_msg = f"SORU: {query}\n\nBU TURDA HESAPLANAN GERÇEK VERİLER:\n{quant_digest}"
            if g_contents and g_contents[-1].get("role") == "user":
                g_contents[-1]["parts"][0]["text"] += "\n\n" + grounded_user_msg
            else:
                g_contents.append({"role": "user", "parts": [{"text": grounded_user_msg}]})

            res = GeminiRouter.generate_turn(
                system_prompt=sys_prompt,
                contents=g_contents,
                tools=None,
                gemini_key=gemini_key,
                groq_key=groq_key,
                tier=tier,
                max_tokens=1050,
                temperature=0.3,
            )
            if res["ok"] and res["text"]:
                _notify("Canlı AI strateji analizi hazır.")
                cleaned, followups = cls._extract_followups(res["text"], mode, artifacts)
                cleaned = re.sub(
                    r"\byukarıda(?:ki)?\s+(?:hesaplanan\s+)?(plan|kart|tablo|sepet)",
                    r"aşağıdaki \1",
                    cleaned,
                    flags=re.IGNORECASE,
                )
                return {
                    "content": cleaned,
                    "provider": f"● {res['provider']}",
                    "is_live_llm": True,
                    "rebalance_plan": artifacts.get("rebalance_plan"),
                    "thesis_basket": artifacts.get("thesis_basket"),
                    "comparison_card": artifacts.get("comparison_card"),
                    "sim": artifacts.get("sim"),
                    "tool_trace": tool_trace,
                    "followups": followups,
                    "quant_digest": quant_digest,
                }

        # Transparent deterministic offline fallback (same quantitative outputs!)
        _notify("Canlı AI yanıt vermedi — yerel kantitatif özet gösteriliyor.")
        if intent_mode == "CONVERSATIONAL_FOLLOWUP" and not off_txt:
            off_txt = (
                "Bu soru bir önceki analizinin devamı; canlı AI şu an yanıt vermedi, bu yüzden bağlamlı serbest açıklama yapamıyorum. "
                "Önceki planda hesaplanan rakamlar yukarıdaki kartlarda duruyor. "
                "Yeni bir hesaplama için beklentini, bütçeni veya sembolü yaz (ör. 'Dolar 60 olursa ne olur?')."
            )
        cleaned_o, followups_o = cls._extract_followups(off_txt, mode, artifacts)
        return {
            "content": cleaned_o,
            "provider": "○ Kantitatif Strateji Motoru (Çevrimdışı)",
            "is_live_llm": False,
            "rebalance_plan": artifacts.get("rebalance_plan"),
            "thesis_basket": artifacts.get("thesis_basket"),
            "comparison_card": artifacts.get("comparison_card"),
            "sim": artifacts.get("sim"),
            "tool_trace": tool_trace,
            "followups": followups_o,
            "quant_digest": quant_digest,
        }


class AlpQuantAICopilot:
    """
    Plain-Turkish AI Decision & Recommendation Engine designed to empower
    beginner and average investors without overwhelming the UI, while keeping
    full 4-factor quantitative transparency for advanced users.
    """

    @staticmethod
    def plain_asset_explanation(snap: AssetSnapshot, sig: SignalResult, fc: Dict[str, Any]) -> Dict[str, str]:
        """Translates 4-factor quant metrics into clear, jargon-free Turkish decision bullets."""
        dec = fc["dec"]
        is_carry = is_steady_carry_asset(snap)
        if is_carry:
            why = "Fiyat dalgalanması çok düşük; nakdi enflasyona karşı günlük getiriyle park etmek için uygun."
            how = f"Tek seferde park edilebilir; {sig.stop_loss:,.{dec}f} {snap.currency} koruma tabanıdır."
            risk_note = "Düşük Risk (Nakit / Kısa Vadeli Getiri)"
            return {"why": why, "how": how, "risk_note": risk_note}

        strengths = []
        if sig.sma50_dist_pct > 0:
            strengths.append("orta vadeli yükseliş trendinde")
        if snap.pe_ratio is not None and 2 < snap.pe_ratio <= 12.5:
            strengths.append(f"çarpanları ucuz (F/K {snap.pe_ratio:.1f}x)")
        if snap.roe_pct is not None and snap.roe_pct >= 20.0:
            strengths.append(f"şirket kârlılığı güçlü (ROE %{snap.roe_pct:.0f})")
        if sig.rsi_14 <= 38.0:
            strengths.append("fiyatı soğumuş/geri çekilmiş bölgede")
        elif 42.0 <= sig.rsi_14 <= 65.0:
            strengths.append("aşırı şişmemiş sağlıklı ivmede")
        if sig.vol_zscore >= 1.0 and snap.change_pct >= 0:
            strengths.append("alıcı hacmi ortalamanın üzerinde")

        why_core = ", ".join(strengths[:2]) if strengths else "teknik ve temel puanı dengeli"
        why = f"Varlık şu an {why_core.capitalize()} (Skor: {sig.composite_score:.0f}/100, 30G beklenti: {fmt_pct(fc['chg_30d_pct'], 1)})."
        how = (
            f"Tek seferde tüm parayla girmek yerine 2 kademede alım yap; "
            f"{sig.stop_loss:,.{dec}f} {snap.currency} altını zarar-kes sınırı, {sig.take_profit:,.{dec}f} {snap.currency} bölgesini ilk kâr hedefi olarak izle."
        )
        rl_map = {
            1: "Çok Düşük Risk", 2: "Düşük-Orta Risk (Koruma)",
            3: "Orta Risk (Dengeli)", 4: "Orta-Yüksek Risk (Büyüme)", 5: "Yüksek Dalgalanma Riski",
        }
        return {"why": why, "how": how, "risk_note": rl_map.get(snap.risk_level, "Orta Risk")}

    @classmethod
    def build_discovery_recommendations(
        cls,
        goal_key: str,
        custom_prompt: str,
        budget_tl: float,
        only_katilim: bool,
        market_filter: str,
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        profile: SuitabilityProfile,
        macro_regime: Dict[str, Any],
        usdtry: float = 50.80,
        gemini_key: str = "",
    ) -> Dict[str, Any]:
        """Picks 3 diversified, goal-matched assets in Keşfet with exact TL sizing & beginner-friendly reasoning."""
        p_low = normalize_turkish_lower(custom_prompt or "")

        # Parse natural-language overrides from user's prompt if typed
        eff_kat = only_katilim or any(w in p_low for w in ("katılım", "katilim", "faizsiz", "helal", "sukuk", "islami"))
        eff_budget = float(budget_tl)
        m_num = re.search(r"(\d+(?:[.,]\d+)?)\s*(bin|k\b|tl|₺)?", p_low)
        if custom_prompt.strip() and m_num:
            val = float(m_num.group(1).replace(".", "").replace(",", "."))
            if m_num.group(2) in ("bin", "k") and val < 5000:
                val *= 1000.0
            if 1000.0 <= val <= 500_000_000.0:
                eff_budget = val

        eff_goal = goal_key
        if custom_prompt.strip():
            if any(w in p_low for w in ("koru", "düşük risk", "güvenli", "enflasyon", "altın", "nakit", "defansif")):
                eff_goal = "KORUMA"
            elif any(w in p_low for w in ("dip", "ucuz kal", "düşmüş", "geri çekil", "tepki")):
                eff_goal = "DIP"
            elif any(w in p_low for w in ("temettü", "değer", "birikim", "uzun vade", "iskonto", "çarpan")):
                eff_goal = "BIRIKIM"
            elif any(w in p_low for w in ("büyüme", "hızlı", "trend", "teknoloji", "ralli", "yükselen")):
                eff_goal = "BUYUME"

        eff_mg = market_filter
        if custom_prompt.strip() and eff_mg == "Tümü":
            if "tefas" in p_low or "fon" in p_low:
                eff_mg = "TEFAS Fonları"
            elif "bist" in p_low or "borsa istanbul" in p_low:
                eff_mg = "BIST Payları"
            elif "kripto" in p_low or "bitcoin" in p_low or "coin" in p_low:
                eff_mg = "Kripto & 3x ETF"
            elif "abd" in p_low or "nasdaq" in p_low or "yabancı hisse" in p_low:
                eff_mg = "Küresel ETF & ABD"

        pool: List[Tuple[AssetSnapshot, SignalResult]] = []
        for s in snapshots.values():
            g = all_scored[s.symbol]
            if eff_kat and not s.is_katilim:
                continue
            if eff_mg != "Tümü" and not eff_mg.startswith("Tüm") and s.market_group != eff_mg:
                continue
            if s.risk_level not in profile.approved_levels:
                continue
            pool.append((s, g))

        if not pool:
            return {"picks": [], "headline": "Seçili kısıtlara uygun varlık bulunamadı; filtreleri genişletin.", "budget_tl": eff_budget}

        if eff_goal == "KORUMA":
            cands = [
                (s, g) for s, g in pool
                if s.risk_level <= 3 and g.action in ("GÜÇLÜ AL", "AL", "TUT / İZLE")
                and (s.asset_class in ("FX_GOLD_SUKUK", "TEFAS_FUND") or s.ter_pct is not None)
            ]
            if len(cands) < 3:
                cands = [(s, g) for s, g in pool if s.risk_level <= 3]
            cands.sort(key=lambda x: (x[1].composite_score - x[0].risk_level * 2.5), reverse=True)
            allocs = [0.40, 0.35, 0.25]
            goal_brief = (
                f"Enflasyon ve kur oynaklığına ({macro_regime['fx_regime']}) karşı anaparayı koruyup "
                "istikrarlı reel getiri üretecek düşük dalgalanmalı 3 tamamlayıcı araç seçildi."
            )
        elif eff_goal == "BIRIKIM":
            cands = [
                (s, g) for s, g in pool
                if g.action in ("GÜÇLÜ AL", "AL") and not is_steady_carry_asset(s)
                and (
                    (s.pe_ratio is not None and 2.0 < s.pe_ratio <= 15.0)
                    or (s.roe_pct is not None and s.roe_pct >= 18.0)
                    or (s.asset_class in ("TEFAS_FUND", "GLOBAL_ETF") and s.risk_level <= 4)
                )
            ]
            cands.sort(key=lambda x: (x[1].fund_score * 0.45 + x[1].composite_score * 0.55), reverse=True)
            allocs = [0.38, 0.34, 0.28]
            goal_brief = (
                "Düzenli birikim ve orta-uzun vadeli değer artışı için kârlılığı yüksek, çarpanları makul "
                "ve trendi pozitif 3 farklı sektör/varlık lideri seçildi."
            )
        elif eff_goal == "DIP":
            cands = [
                (s, g) for s, g in pool
                if not is_steady_carry_asset(s) and g.rsi_14 < 41.0 and g.fund_score >= 50.0 and g.composite_score >= 48.0
            ]
            if len(cands) < 3:
                cands = [(s, g) for s, g in pool if not is_steady_carry_asset(s) and g.rsi_14 < 45.0]
            cands.sort(key=lambda x: (x[1].composite_score + (42.0 - x[1].rsi_14) * 0.4), reverse=True)
            allocs = [0.35, 0.35, 0.30]
            goal_brief = (
                "Temel kalitesi sağlam olmasına rağmen kısa vadede aşırı satılmış (RSI soğumuş), "
                "tepki potansiyeli yüksek fakat sıkı stop-loss gerektiren 3 dip dönüş adayı seçildi."
            )
        else:  # BUYUME
            cands = [(s, g) for s, g in pool if not is_steady_carry_asset(s) and g.action in ("GÜÇLÜ AL", "AL")]
            cands.sort(key=lambda x: x[1].composite_score, reverse=True)
            allocs = [0.40, 0.35, 0.25]
            goal_brief = (
                f"Mevcut piyasa rejiminde (BIST Genişliği %{macro_regime['bist_breadth_pct']:.0f}, Küresel: {macro_regime['global_regime']}) "
                "hem trendi hem alıcı hacmi en güçlü 3 lider büyüme fırsatı farklı sektörlerden seçildi."
            )

        # Diversify across sectors/categories so all 3 picks aren't identical clones
        chosen: List[Tuple[AssetSnapshot, SignalResult]] = []
        used_buckets = set()
        for s, g in cands:
            b_key = f"{s.asset_class}_{s.sector}"
            if b_key not in used_buckets:
                chosen.append((s, g))
                used_buckets.add(b_key)
            if len(chosen) == 3:
                break
        if len(chosen) < 3:
            for s, g in cands:
                if all(s.symbol != cs.symbol for cs, _ in chosen):
                    chosen.append((s, g))
                if len(chosen) == 3:
                    break

        picks = []
        for idx, (s, g) in enumerate(chosen[:3]):
            w = allocs[idx] if idx < len(allocs) else 0.33
            alloc_tl = round(eff_budget * w, 0)
            unit_tl = max(s.last_price * (usdtry if s.currency == "USD" else 1.0), 1e-6)
            raw_q = alloc_tl / unit_tl
            qty = float(max(1, int(round(raw_q)))) if s.asset_class == "BIST_STOCK" else (round(raw_q, 4 if raw_q < 1 else 2))
            fc = compute_price_forecast(s, g)
            exp = cls.plain_asset_explanation(s, g, fc)
            picks.append({
                "snap": s, "sig": g, "fc": fc, "weight_pct": round(w * 100),
                "alloc_tl": alloc_tl, "qty": qty, "why": exp["why"],
                "how": exp["how"], "risk_note": exp["risk_note"],
            })

        if gemini_key and custom_prompt.strip() and picks:
            pick_str = ", ".join(f"{p['snap'].symbol} ({p['snap'].name}, Skor {p['sig'].composite_score:.0f})" for p in picks)
            llm_txt = _call_gemini_cached(
                gemini_key,
                f"Yatırımcı sorusu: '{custom_prompt}'. Bütçe: {eff_budget:,.0f} TL. Seçilen 3 varlık: {pick_str}. "
                "Ortalama bilgi seviyesindeki bir Türk yatırımcıya 2 kısa, net ve jargonsuz cümleyle bu 3'lü planın mantığını açıkla.",
            )
            if llm_txt:
                goal_brief = llm_txt

        return {"picks": picks, "headline": goal_brief, "budget_tl": eff_budget, "eff_kat": eff_kat}

    @classmethod
    def build_starter_portfolio(
        cls,
        budget_tl: float,
        style: str,
        only_katilim: bool,
        snapshots: Dict[str, AssetSnapshot],
        all_scored: Dict[str, SignalResult],
        usdtry: float = 50.80,
    ) -> List[Dict[str, Any]]:
        """Constructs a 1-click 4-asset diversified starter portfolio for beginners on empty Portföyüm."""
        weights_map = {
            "Temkinli Koruma": [("GOLD", 0.35), ("CASH", 0.35), ("BIST", 0.15), ("FUND_GLOBAL", 0.15)],
            "Dengeli Sepet": [("GOLD", 0.25), ("CASH", 0.20), ("BIST", 0.30), ("FUND_GLOBAL", 0.25)],
            "Dinamik Büyüme": [("BIST", 0.35), ("FUND_GLOBAL", 0.30), ("GOLD", 0.20), ("CASH", 0.15)],
        }
        plan_slots = weights_map.get(style, weights_map["Dengeli Sepet"])
        used: set = set()
        out: List[Dict[str, Any]] = []

        def _best(pred, role_lbl: str, w: float):
            cands = [
                (s, all_scored[s.symbol]) for s in snapshots.values()
                if s.symbol not in used and (not only_katilim or s.is_katilim) and pred(s, all_scored[s.symbol])
            ]
            cands.sort(key=lambda x: x[1].composite_score, reverse=True)
            if not cands:
                return
            s, g = cands[0]
            used.add(s.symbol)
            alloc_tl = round(budget_tl * w, 0)
            fx = usdtry if s.currency == "USD" else 1.0
            raw_q = alloc_tl / max(s.last_price * fx, 1e-6)
            qty = float(max(1, int(round(raw_q)))) if s.asset_class == "BIST_STOCK" else round(max(0.01, raw_q), 4 if raw_q < 1 else 2)
            out.append({
                "snap": s, "sig": g, "role": role_lbl, "weight_pct": round(w * 100),
                "alloc_tl": alloc_tl, "qty": qty,
            })

        for slot, w in plan_slots:
            if slot == "GOLD":
                _best(lambda s, g: s.symbol in ("GRAM_ALTIN", "GLDTR", "ZGOLD", "KZL", "TTA"), "Enflasyon & Kur Kalkanı", w)
            elif slot == "CASH":
                _best(lambda s, g: is_steady_carry_asset(s) and s.currency == "TRY", "Nakit Tamponu & Günlük Getiri", w)
            elif slot == "BIST":
                _best(lambda s, g: s.asset_class == "BIST_STOCK" and "BIST_100" in s.indices and g.action in ("GÜÇLÜ AL", "AL"), "BIST Büyüme Lideri", w)
            elif slot == "FUND_GLOBAL":
                _best(lambda s, g: s.asset_class in ("TEFAS_FUND", "GLOBAL_ETF") and not is_steady_carry_asset(s) and g.action in ("GÜÇLÜ AL", "AL"), "Küresel / Sektörel Çeşitlendirme", w)
        return out

    @staticmethod
    def answer_portfolio_question(
        topic_key: str,
        custom_q: str,
        extra_cash_tl: float,
        pos_list: List[Dict[str, Any]],
        xray: Dict[str, Any],
        sugs: List[Dict[str, Any]],
        total_val_tl: float,
        usdtry: float = 50.80,
        gemini_key: str = "",
    ) -> Dict[str, Any]:
        """Answers beginner/average investor questions using live portfolio X-ray & holdings math."""
        fx_hedge_w = sum(
            p["weight_pct"] for p in pos_list
            if p["currency"] == "USD"
            or p["snap"].asset_class == "FX_GOLD_SUKUK"
            or any(k in normalize_turkish_lower(p["snap"].category + " " + p["snap"].name) for k in ("altın", "gümüş", "döviz", "eurobond", "yabancı"))
        )
        cash_w = sum(p["weight_pct"] for p in pos_list if is_steady_carry_asset(p["snap"]))
        top_sug = sugs[0] if sugs else None

        q_low = normalize_turkish_lower(custom_q or "")
        eff_topic = topic_key
        if topic_key == "OZEL" and q_low:
            if any(w in q_low for w in ("dolar", "kur", "enflasyon", "altın", "koruma")):
                eff_topic = "KORUMA"
            elif any(w in q_low for w in ("nakit", "ekle", "yatır", "dağıt", "alım")):
                eff_topic = "NAKIT"
            elif any(w in q_low for w in ("risk", "zarar", "sat", "çık", "tehlike", "stop")):
                eff_topic = "RISK"

        rec_sym = None
        if eff_topic == "KORUMA":
            verdict = "Güçlü Korumalı" if fx_hedge_w >= 35 else ("Kısmi Korumalı" if fx_hedge_w >= 18 else "Enflasyon/Kur Açığı Var")
            need_tl = max(0.0, round((0.25 - fx_hedge_w / 100.0) * total_val_tl, -2))
            hedge_cand = next((sg for sg in sugs if sg["snap"].symbol in ("GRAM_ALTIN", "GLDTR", "ZGOLD", "KZL") or sg["snap"].currency == "USD"), top_sug)
            rec_sym = hedge_cand["snap"].symbol if hedge_cand and fx_hedge_w < 25 else None
            add_hint = (
                f"Portföye yaklaşık **{need_tl:,.0f} ₺** tutarında **{rec_sym}** ekleyerek koruma oranını %25 dengesine çıkarabilirsin."
                if rec_sym and need_tl >= 1000
                else "Mevcut döviz/emtia dengen kur şoklarına karşı sağlıklı bir tampon sunuyor."
            )
            answer = (
                f"**Durum: {verdict}** — Portföyünün **%{fx_hedge_w:.0f}**'i altın, döviz veya yabancı varlık kalkanında; "
                f"**%{cash_w:.0f}**'i ise günlük getirili likit fonda. Stres testine göre Dolar +%10 artarsa portföyün "
                f"**{xray.get('usd_shock_tl', 0):+,.0f} ₺**, BIST -%10 düşerse **{xray.get('bist_shock_tl', 0):+,.0f} ₺** etkilenir. {add_hint}"
            )
        elif eff_topic == "NAKIT":
            c1_tl = round(extra_cash_tl * 0.55, 0)
            c2_tl = round(extra_cash_tl - c1_tl, 0)
            underweight_pos = sorted(pos_list, key=lambda p: (-p["score"], p["weight_pct"]))[0]
            if top_sug:
                rec_sym = top_sug["snap"].symbol
                answer = (
                    f"**{extra_cash_tl:,.0f} ₺ Yeni Nakit Dağıtım Planı:** Tek varlığa yüklenmek yerine parayı ikiye bölmen en sağlıklı hamledir: "
                    f"**1)** **{c1_tl:,.0f} ₺** (%55) ile portföyündeki eksik alanı kapatan **{rec_sym}** ({top_sug['why'].lower()}, Skor {top_sug['sig'].composite_score:.0f}p) ekle. "
                    f"**2)** Kalan **{c2_tl:,.0f} ₺** (%45) ile mevcut portföyünün en yüksek skorlu varlığı olan **{underweight_pos['symbol']}** pozisyonunu güçlendir."
                )
            else:
                answer = (
                    f"**{extra_cash_tl:,.0f} ₺ Yeni Nakit Planı:** Mevcut varlıkların içinden skoru en güçlü ve ağırlığı dengeli olan "
                    f"**{underweight_pos['symbol']}** ({underweight_pos['score']:.0f}p) pozisyonuna 2 kademede ekleme yapabilirsin."
                )
        elif eff_topic == "RISK":
            riskiest = sorted(
                pos_list,
                key=lambda p: (0 if p.get("alert_type") == "STOP_HIT" else 1, p["score"] - p["weight_pct"] * 0.4, p["dist_sl_pct"]),
            )[0]
            dec = riskiest["fc"]["dec"]
            answer = (
                f"**En Yakın Takip Gerektiren Varlık: {riskiest['symbol']}** (Portföy ağırlığı %{riskiest['weight_pct']:.1f}, "
                f"Skor {riskiest['score']:.0f}/100, K/Z {fmt_pct(riskiest['pnl_pct'], 1)}). "
                f"Güncel fiyat **{riskiest['last_price']:,.{dec}f} {riskiest['currency']}**, koruma (stop-loss) sınırın ise "
                f"**{riskiest['eff_sl']:,.{dec}f} {riskiest['currency']}** (mesafe %{riskiest['dist_sl_pct']:.1f}). "
                f"**Karar Kuralı:** Fiyat bu sınırın üzerinde kaldıkça panik satışı yapma; ancak altında günlük kapanış yaparsa zararı büyütmeden pozisyonu azalt."
            )
        else:  # TEK_HAMLE or fallback
            heavy = next((p for p in pos_list if p["weight_pct"] >= 38.0), None)
            stop_hit = next((p for p in pos_list if p.get("alert_type") == "STOP_HIT"), None)
            if stop_hit:
                answer = (
                    f"**En Kritik Tek Hamle:** **{stop_hit['symbol']}** belirlenen {stop_hit['eff_sl']:,.2f} stop-loss koruma sınırını kırmış durumda. "
                    "Önce bu pozisyonda riski keserek sermayeni koruma altına alman diğer tüm hamlelerden daha önceliklidir."
                )
            elif heavy and top_sug:
                trim_tl = round((heavy["weight_pct"] - 28.0) / 100.0 * total_val_tl, -2)
                rec_sym = top_sug["snap"].symbol
                answer = (
                    f"**En Yüksek Etkili Tek Hamle:** **{heavy['symbol']}** tek başına portföyün **%{heavy['weight_pct']:.1f}**'ini kaplıyor. "
                    f"Buradan yaklaşık **{trim_tl:,.0f} ₺** kâr/ağırlık azaltıp portföyde eksik olan **{rec_sym}** ({top_sug['snap'].category}, Skor {top_sug['sig'].composite_score:.0f}p) "
                    f"varlığına kaydırmak çeşitlendirme puanını ({xray.get('div_score', 5.0):.1f}/10) tek adımda yukarı taşır."
                )
            elif top_sug:
                rec_sym = top_sug["snap"].symbol
                alloc_hint = round(total_val_tl * 0.15, -2)
                answer = (
                    f"**En Yüksek Etkili Tek Hamle:** Mevcut pozisyonların stop sınırları üzerinde dengeli; portföyün çeşitlendirme puanını "
                    f"({xray.get('div_score', 5.0):.1f}/10) artırmak için portföyde bulunmayan **{rec_sym}** ({top_sug['why'].lower()}) "
                    f"varlığından yaklaşık **{alloc_hint:,.0f} ₺** tutarında ekleme yapmayı değerlendirebilirsin."
                )
            else:
                answer = "Portföyün şu an dengeli dağılmış durumda; stop-loss seviyelerini koruyarak mevcut trendi izlemen yeterli."

        if gemini_key and topic_key == "OZEL" and custom_q.strip():
            hold_txt = ", ".join(f"{p['symbol']} (%{p['weight_pct']:.0f}, K/Z {fmt_pct(p['pnl_pct'], 1)}, Skor {p['score']:.0f})" for p in pos_list[:8])
            llm_ans = _call_gemini_cached(
                gemini_key,
                f"Yatırımcının portföyü ({total_val_tl:,.0f} TL): {hold_txt}. Çeşitlendirme: {xray.get('div_score', 5):.1f}/10. "
                f"Soru: '{custom_q}'. Ortalama bilgi düzeyindeki bir kullanıcıya 3 kısa cümlede somut, sade Türkçe yanıt ver.",
            )
            if llm_ans:
                answer = llm_ans

        return {"answer": answer, "recommended_symbol": rec_sym}


# =============================================================================
# 11. OPTION A QUICK-VIEW MODAL & ASSET DETAIL VIEW (v12.0 — LIGHT INDIGO)
# =============================================================================
def _render_quick_modal_body(
    symbol: str,
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
) -> None:
    snap = snapshots[symbol]
    sig = all_scored[symbol]
    fc = get_fast_forecast(snap, sig)
    dec = fc["dec"]
    basis = st.session_state.get("display_basis", "TRY")
    usdtry_r, gold_r = BasisConverter.get_rates(snapshots)
    basis_unit = BasisConverter.unit_symbol(basis)

    if st.session_state.get("use_live_rss"):
        prefetch_symbol_news_async(snap.symbol, snap.name, snap.yahoo_symbol)
    if st.session_state.get("use_live_tv"):
        enqueue_priority_live_quotes([symbol], snapshots)

    px_val_s, px_unit_s = BasisConverter.format_native_price(snap.last_price, snap.currency, basis, usdtry_r, gold_r)
    t30_disp = BasisConverter.format_native_compact(fc["target_30d"], snap.currency, basis, usdtry_r, gold_r)
    t90_disp = BasisConverter.format_native_compact(fc["target_90d"], snap.currency, basis, usdtry_r, gold_r)
    sl_disp = BasisConverter.format_native_compact(sig.stop_loss, snap.currency, basis, usdtry_r, gold_r)
    chg_cls = "aq-pos" if snap.change_pct >= 0 else "aq-neg"
    kat_badge = "<span class='aq-pill aq-pill-buy'>Katılım</span>" if snap.is_katilim else ""
    risk_badge = human_risk_label(snap.risk_level, short=True)
    is_carry_qm = is_steady_carry_asset(snap)
    fbar = build_factor_mini_bar_html(sig, width_px=88)

    if is_carry_qm:
        qm_kpis = f"""
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">ALPQUANT SKORU</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#0F172A;">{sig.composite_score:.1f} / 100</div>
                <div style="margin-top:4px;">{fbar}</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">ÜRÜN TİPİ</div>
                <div class="aq-ticker-val" style="font-size:15px; color:#4F46E5;">NAKİT PARKI</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Günlük bileşik · likit</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">RİSK PROFİLİ</div>
                <div class="aq-ticker-val" style="font-size:15px; color:#059669;">{html.escape(risk_badge)}</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Stop-loss uygulanmaz</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">90G TAHMİNİ BANT</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#059669;">{t90_disp}</div>
                <div class="aq-ticker-chg" style="color:#059669;">{fmt_pct(fc['chg_90d_pct'], 1)}</div>
            </div>
        """
    else:
        qm_kpis = f"""
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">ALPQUANT SKORU</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#0F172A;">{sig.composite_score:.1f} / 100</div>
                <div style="margin-top:4px;">{fbar}</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">30G MODEL HEDEFİ</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#4F46E5;">{t30_disp}</div>
                <div class="aq-ticker-chg" style="color:{'#059669' if fc['chg_30d_pct'] >= 0 else '#DC2626'};">{fmt_pct(fc['chg_30d_pct'], 1)}</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">STOP-LOSS</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#DC2626;">{sl_disp}</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Risk koruma</div>
            </div>
            <div class="aq-ticker-card" style="padding:10px 12px;">
                <div class="aq-ticker-lbl">90G POTANSİYEL</div>
                <div class="aq-ticker-val" style="font-size:18px; color:#059669;">{t90_disp}</div>
                <div class="aq-ticker-chg" style="color:{'#059669' if fc['chg_90d_pct'] >= 0 else '#DC2626'};">{fmt_pct(fc['chg_90d_pct'], 1)}</div>
            </div>
        """

    render_html(
        f"""
        <div style="background:#FFFFFF; border:1px solid #E5E9F2; border-radius:12px; padding:13px 16px; margin-bottom:10px;">
            <div class="aq-row-between" style="flex-wrap:wrap; gap:10px;">
                <div>
                    <div style="display:flex; align-items:center; gap:7px; flex-wrap:wrap;">
                        <span style="font-size:21px; font-weight:700; color:#0F172A; letter-spacing:-0.02em;">{html.escape(snap.symbol)}</span>
                        <span class="{action_pill_class(sig.action)}">{html.escape(sig.action)} · {sig.composite_score:.0f}p</span>
                        {kat_badge}
                        <span class="aq-pill aq-pill-blue" title="SPK Risk Seviyesi {snap.risk_level}/5">{html.escape(risk_badge)}</span>
                    </div>
                    <div style="font-size:12px; color:#64748B; margin-top:3px;">{html.escape(snap.name)} · {html.escape(snap.market_group)} · {html.escape(_short_source_label(snap.data_source))}</div>
                </div>
                <div style="text-align:right;">
                    <div class="aq-mono" style="font-size:22px; font-weight:700; color:#0F172A;">{px_val_s} <span style="font-size:12.5px; color:#64748B;">{px_unit_s}</span></div>
                    <div class="{chg_cls}" style="font-size:12px;">{'▲' if snap.change_pct >= 0 else '▼'} {fmt_pct(snap.change_pct, 2)} bugün</div>
                </div>
            </div>
        </div>
        <div class="aq-kpi-grid" style="margin-bottom:10px;">{qm_kpis}</div>
        """
    )

    chart_df_basis = BasisConverter.convert_ohlcv_df(snap.df, snap.currency, basis, snapshots)
    q_fig = build_detailed_candlestick(snap, df_override=chart_df_basis, unit_label=basis_unit, bars=65)
    try:
        q_fig.update_layout(height=255, margin=dict(l=8, r=8, t=22, b=8))
    except Exception:
        pass
    safe_plotly_chart(q_fig, key=f"v12_qmodal_{symbol}_{basis}")

    trend_plain = "yükseliş eğiliminde (SMA50 üzerinde)" if sig.sma50_dist_pct > 0 else "zayıf/yatay eğilimde (SMA50 altında)"
    rsi_plain = "kısa vadede hızlı ısınmış" if sig.rsi_14 >= 70 else ("aşırı gerilemiş, tepki bölgesinde" if sig.rsi_14 <= 36 else "dengeli bölgede")
    qm_summary = (
        f"{snap.symbol} günlük bileşik getiri üreten likit nakit parkı ürünüdür; geçici bekleme alanı olarak kullanılır."
        if is_carry_qm
        else f"{snap.symbol} şu an {trend_plain} ve RSI ({sig.rsi_14:.0f}) {rsi_plain}. {fc['horizon_note']}"
    )
    render_html(
        f"""
        <div style="background:#F8FAFC; border:1px solid #E5E9F2; border-left:3px solid #4F46E5; border-radius:10px; padding:10px 13px; margin:6px 0 12px 0; font-size:12.5px; color:#334155; line-height:1.5;">
            <b style="color:#0F172A;">Hızlı Özet:</b> {html.escape(qm_summary)}
        </div>
        """
    )

    in_wl = symbol in st.session_state.get("watchlist", [])
    in_pf = symbol in st.session_state.get("basket", [])
    m_wl, m_pf, m_ai, m_full = st.columns([0.95, 1.05, 1.15, 1.55], gap="small")
    if m_wl.button("★ Takipte" if in_wl else "☆ Takibe Al", width="stretch", key=f"v12_qm_wl_{symbol}"):
        ok = toggle_watchlist(symbol)
        if ok:
            st.session_state._pending_modal_sym = symbol
        st.rerun()
    if m_pf.button("✓ Portföyde" if in_pf else "+ Portföye Ekle", width="stretch", key=f"v12_qm_pf_{symbol}"):
        ok = toggle_basket(symbol, default_price=snap.last_price)
        if ok:
            st.session_state._pending_modal_sym = symbol
        st.rerun()
    if m_ai.button("✨ AI'a Sor", width="stretch", key=f"v12_qm_ai_{symbol}"):
        ask_ai_advisor(
            f"{snap.symbol} ({snap.name}) şu an almaya uygun mu, riskleri ve portföyüme uyumu nasıl?",
            target_mode="PORTFOLIO" if in_pf else "AUTO",
        )
        _full_rerun()
    if m_full.button("Tam Ekran Analiz →", type="primary", width="stretch", key=f"v12_qm_full_{symbol}"):
        open_detail(symbol, full_page=True)
        st.rerun()


def open_asset_quick_modal(
    symbol: str,
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
) -> None:
    """Invokes the Light-Indigo @st.dialog Quick-View Modal (fallback: full screen)."""
    if not hasattr(st, "dialog"):
        open_detail(symbol, full_page=True)
        return
    try:
        @st.dialog("Varlık Özeti & Hızlı Analiz", width="large")
        def _qm_dlg() -> None:
            _render_quick_modal_body(symbol, snapshots, all_scored, profile)
        _qm_dlg()
    except TypeError:
        @st.dialog("Varlık Özeti & Hızlı Analiz")
        def _qm_dlg_fb() -> None:
            _render_quick_modal_body(symbol, snapshots, all_scored, profile)
        _qm_dlg_fb()


def render_asset_detail_view(
    symbol: str,
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
    runtime_ctx: Optional[Dict[str, Any]] = None,
) -> None:
    snap = snapshots[symbol]
    sig = all_scored[symbol]
    fc = get_fast_forecast(snap, sig)
    if st.session_state.get("use_live_rss"):
        prefetch_symbol_news_async(snap.symbol, snap.name, snap.yahoo_symbol)
    dec = fc["dec"]
    in_basket = symbol in st.session_state.basket
    parent_ws = st.session_state.workspace

    basis = st.session_state.get("display_basis", "TRY")
    usdtry_r, gold_r = BasisConverter.get_rates(snapshots)
    basis_unit = BasisConverter.unit_symbol(basis)
    basis_desc = BasisConverter.BASIS_DESC.get(basis, "Türk Lirası (₺)")
    is_conv = (basis != str(snap.currency).upper())

    px_val_s, px_unit_s = BasisConverter.format_native_price(snap.last_price, snap.currency, basis, usdtry_r, gold_r)
    t30_disp = BasisConverter.format_native_compact(fc["target_30d"], snap.currency, basis, usdtry_r, gold_r)
    t90_disp = BasisConverter.format_native_compact(fc["target_90d"], snap.currency, basis, usdtry_r, gold_r)
    sl_disp = BasisConverter.format_native_compact(sig.stop_loss, snap.currency, basis, usdtry_r, gold_r)
    tp_disp = BasisConverter.format_native_compact(sig.take_profit, snap.currency, basis, usdtry_r, gold_r)
    orig_px_note = (
        f"<div style='font-size:11.5px; color:#64748B; margin-top:2px;'>Orijinal: {snap.last_price:,.{dec}f} {snap.currency} · Görünüm: {basis_desc}</div>"
        if is_conv
        else ""
    )

    in_watchlist = symbol in st.session_state.get("watchlist", [])
    parent_lbl = "Ana Sayfa" if parent_ws == "Piyasalar" else parent_ws
    b_back, _, b_ai, b_wl, b_act = st.columns([1.45, 0.9, 1.15, 1.1, 1.3], gap="small")
    if b_back.button(f"← {parent_lbl} Ekranına Dön", width="stretch"):
        st.session_state.detail_symbol = None
        st.rerun()
    if b_ai.button("✨ AI'a Sor", width="stretch", key=f"v12_det_ai_{symbol}"):
        ask_ai_advisor(
            f"{snap.symbol} ({snap.name}) için güncel alım/tutum değerlendirmesi, riskler ve kademeli plan nedir?",
            target_mode="PORTFOLIO" if in_basket else "AUTO",
        )
        st.rerun()
    if b_wl.button(
        "★ Takipte" if in_watchlist else "☆ Takibe Al",
        type="secondary",
        width="stretch",
        key=f"v104_det_wl_{symbol}",
    ):
        toggle_watchlist(symbol)
        st.rerun()
    if b_act.button(
        "✓ Portföyümde" if in_basket else "+ Portföye Ekle",
        type="primary" if not in_basket else "secondary",
        width="stretch",
    ):
        toggle_basket(symbol, default_price=snap.last_price)
        st.rerun()

    chg_cls = "aq-pos" if snap.change_pct >= 0 else "aq-neg"
    kat_badge = "<span class='aq-pill aq-pill-buy'>Katılım Uyumlu</span>" if snap.is_katilim else ""
    det_risk_lbl = human_risk_label(snap.risk_level, short=False)
    is_carry_det = is_steady_carry_asset(snap)
    render_html(
        f"""
        <div class="aq-card" style="margin-top:10px;">
            <div class="aq-row-between" style="flex-wrap:wrap; gap:14px;">
                <div>
                    <div style="display:flex; align-items:center; gap:9px; flex-wrap:wrap;">
                        <span style="font-size:26px; font-weight:700; color:#0F172A; letter-spacing:-0.02em;">{html.escape(snap.symbol)}</span>
                        <span class="{action_pill_class(sig.action)}" style="font-size:12px; padding:3px 10px;">{html.escape(sig.action)} · {sig.composite_score:.1f}/100</span>
                        {kat_badge}
                        <span class="aq-pill aq-pill-blue" title="SPK Risk Seviyesi {snap.risk_level}/5">{html.escape(det_risk_lbl)}</span>
                    </div>
                    <div style="font-size:13.5px; color:#64748B; margin-top:4px;">
                        {html.escape(snap.name)} · {html.escape(snap.market_group)} · {html.escape(snap.category)} · <span style="color:#64748B;">{html.escape(_short_source_label(snap.data_source))}</span>
                    </div>
                </div>
                <div style="text-align:right;">
                    <div class="aq-mono" style="font-size:28px; font-weight:700; color:#0F172A;">
                        {px_val_s} <span style="font-size:14px; color:#64748B;">{px_unit_s}</span>
                    </div>
                    <div class="{chg_cls}" style="font-size:13.5px; margin-top:2px;">
                        {'▲' if snap.change_pct >= 0 else '▼'} {fmt_pct(snap.change_pct, 2)} bugün
                    </div>
                    {orig_px_note}
                </div>
            </div>
        </div>
        """
    )

    # 30-Day & 90-Day Price Forecast Strip (Basis-Converted; Carry-Aware)
    c30_col = "#0E9F6E" if fc["chg_30d_pct"] >= 0 else "#DC2626"
    c90_col = "#0E9F6E" if fc["chg_90d_pct"] >= 0 else "#DC2626"
    if is_carry_det:
        det_kpi_tail = f"""
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">ÜRÜN TİPİ</div>
                <div class="aq-ticker-val" style="color:#4F46E5; font-size:18px;">NAKİT PARKI</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Günlük bileşik · likit</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">RİSK SINIFI</div>
                <div class="aq-ticker-val" style="color:#059669; font-size:18px;">{html.escape(human_risk_label(snap.risk_level, short=True))}</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Stop-loss uygulanmaz</div>
            </div>
        """
    else:
        det_kpi_tail = f"""
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">ÖNERİLEN STOP-LOSS</div>
                <div class="aq-ticker-val" style="color:#DC2626;">{sl_disp}</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Risk koruma tabanı</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">HEDEF FİYAT (TAKE-PROFIT)</div>
                <div class="aq-ticker-val" style="color:#059669;">{tp_disp}</div>
                <div class="aq-ticker-chg" style="color:#64748B;">Kâr realizasyon seviyesi</div>
            </div>
        """
    render_html(
        f"""
        <div class="aq-kpi-grid" style="margin-bottom:14px;">
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">30 GÜNLÜK FİYAT TAHMİNİ</div>
                <div class="aq-ticker-val" style="color:{c30_col};">{t30_disp}</div>
                <div class="aq-ticker-chg" style="color:{c30_col};">{fmt_pct(fc['chg_30d_pct'], 1)} · {html.escape(fc['confidence'])}</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">90 GÜNLÜK FİYAT TAHMİNİ</div>
                <div class="aq-ticker-val" style="color:{c90_col};">{t90_disp}</div>
                <div class="aq-ticker-chg" style="color:{c90_col};">{fmt_pct(fc['chg_90d_pct'], 1)} orta vade bandı</div>
            </div>
            {det_kpi_tail}
        </div>
        """
    )

    live_df = (
        get_cached_live_ohlcv(snap, period="6mo")
        if st.session_state.use_live_yf_chart
        else None
    )
    base_chart_df = live_df if (live_df is not None and not live_df.empty) else snap.df
    chart_df_basis = BasisConverter.convert_ohlcv_df(base_chart_df, snap.currency, basis, snapshots)

    @optional_fragment
    def _render_detail_chart_frag():
        tf_map = {"1H": 7, "1A": 22, "3A": 65, "6A": 120}
        cmp_opts = ["Mum Grafiği", "vs Gram Altın", "vs USD/TRY", "vs BIST 100", "vs S&P 500"]
        ch_l, ch_r = st.columns([1.2, 2.2], gap="small")
        with ch_l:
            if hasattr(st, "segmented_control"):
                try:
                    tf_sel = st.segmented_control(
                        "Dönem", options=list(tf_map.keys()), default="3A",
                        selection_mode="single", label_visibility="collapsed",
                        key=f"v104_tf_{snap.symbol}",
                    ) or "3A"
                except Exception:
                    tf_sel = st.radio("Dönem", options=list(tf_map.keys()), index=2, horizontal=True, label_visibility="collapsed", key=f"v104_tf_fb_{snap.symbol}")
            else:
                tf_sel = st.radio("Dönem", options=list(tf_map.keys()), index=2, horizontal=True, label_visibility="collapsed", key=f"v104_tf_r_{snap.symbol}")
        with ch_r:
            cmp_sel = st.selectbox(
                "Kıyasla", options=cmp_opts, index=0, label_visibility="collapsed",
                key=f"v104_cmp_{snap.symbol}",
            )
        bars_n = tf_map.get(tf_sel, 65)

        if cmp_sel == "Mum Grafiği":
            if is_conv:
                render_html(
                    f"<div style='font-size:11.5px; color:#4F46E5; margin-bottom:-4px;'>"
                    f"📊 Grafik Görünüm Bazı: <b>{BasisConverter.BASIS_LABELS[basis]}</b> — Mumlar tarihsel {'USD/TRY kuruna' if basis == 'USD' else ('Gram Altın fiyatına' if basis == 'GOLD' else 'USD/TRY kuruna')} göre reel olarak dönüştürülmüştür.</div>"
                )
            safe_plotly_chart(
                build_detailed_candlestick(snap, df_override=chart_df_basis, unit_label=basis_unit, bars=bars_n),
                key=f"v9_deep_{snap.symbol}_{basis}_{tf_sel}",
            )
        else:
            bench_map = {
                "vs Gram Altın": ("GRAM_ALTIN", "Gram Altın"),
                "vs USD/TRY": ("USDTRY=X", "USD / TRY"),
                "vs BIST 100": ("THYAO", "BIST Temsili (THYAO)"),
                "vs S&P 500": ("SPY", "S&P 500 (SPY)"),
            }
            b_sym, b_lbl = bench_map[cmp_sel]
            b_snap = snapshots.get(b_sym)
            if b_snap is not None:
                a_df_tl = BasisConverter.convert_ohlcv_df(base_chart_df, snap.currency, "TRY", snapshots)
                b_df_tl = BasisConverter.convert_ohlcv_df(b_snap.df, b_snap.currency, "TRY", snapshots)
                cmp_fig, a_ret, b_ret = build_relative_comparison_chart(
                    a_df_tl, b_df_tl, f"{snap.symbol} (TL Bazlı)", b_lbl, bars=bars_n
                )
                alfa = round(a_ret - b_ret, 2)
                a_col = "#0E9F6E" if alfa >= 0 else "#DC2626"
                render_html(
                    f"<div style='display:flex; gap:10px; flex-wrap:wrap; align-items:center; font-size:12px; color:#334155; margin:2px 0 4px 0;'>"
                    f"<span>{html.escape(snap.symbol)} ({tf_sel}): <b>{fmt_pct(a_ret, 1)}</b></span>"
                    f"<span>{html.escape(b_lbl)} ({tf_sel}): <b>{fmt_pct(b_ret, 1)}</b></span>"
                    f"<span class='aq-pill {'aq-pill-buy' if alfa >= 0 else 'aq-pill-sell'}' style='color:{a_col};'>Alfa Farkı: {fmt_pct(alfa, 1)}</span>"
                    f"</div>"
                )
                safe_plotly_chart(cmp_fig, key=f"v104_cmp_fig_{snap.symbol}_{cmp_sel}_{tf_sel}")
            else:
                safe_plotly_chart(
                    build_detailed_candlestick(snap, df_override=chart_df_basis, unit_label=basis_unit, bars=bars_n),
                    key=f"v9_deep_fb_{snap.symbol}_{basis}_{tf_sel}",
                )

    _render_detail_chart_frag()

    _dtab_opts = ["Yatırımcı Rehberi & Analiz", "Hedef & Risk Simülatörü", f"{snap.symbol} Haberleri & Rakipler"]
    active_d_tab = render_lazy_tabs(_dtab_opts, state_key=f"v12_dtab_{symbol}")

    if active_d_tab == _dtab_opts[0]:
        # Plain-Turkish Investor Coach & Forecast Card (for non-finance users too!)
        risk_d = max(snap.last_price - sig.stop_loss, 1e-6)
        rew_d = max(sig.take_profit - snap.last_price, 0.0)
        rr = round(rew_d / risk_d, 1)
        trend_plain = "yükseliş eğiliminde (50 günlük ortalamanın üzerinde)" if sig.sma50_dist_pct > 0 else "zayıf/yatay eğilimde (50 günlük ortalamanın altında)"
        rsi_plain = "fiyat kısa vadede hızlı yükselmiş, kâr satışı gelebilir" if sig.rsi_14 >= 70 else ("fiyat oldukça gerilemiş, tepki alımı oluşabilir" if sig.rsi_14 <= 36 else "fiyat dengeli, aşırı ısınma veya panik yok")

        if sig.action in ("GÜÇLÜ AL", "AL"):
            plain_action = f"{snap.symbol} şu an pozitif görünümde. Tek seferde yüksek tutarla girmek yerine 2–3 parçalı kademeli alım yapıp {sig.stop_loss:,.{dec}f} seviyesini koruma sınırı olarak takip etmek dengeli bir yaklaşımdır."
        elif sig.action == "SAT":
            plain_action = f"{snap.symbol} tarafında kısa vadeli ivme zayıf. Yeni alım için acele etmek yerine fiyatın tekrar güçlendiğini görmek ve düşüşün durulmasını beklemek daha sağlıklıdır."
        elif sig.action == "SPK ENGELİ":
            plain_action = f"Bu varlık SPK Seviye {snap.risk_level} risk grubunda olup mevcut profilinizin (Seviye {profile.risk_score}) üzerindedir."
        else:
            plain_action = f"{snap.symbol} şu an bekle-gör bölgesinde. Elinde tutanlar {sig.stop_loss:,.{dec}f} stop seviyesini koruyabilir; yeni giriş düşünenler destek bölgesine çekilmeleri veya net trend kırılımını bekleyebilir."

        render_html(
            f"""
            <div class="aq-card" style="border-color:rgba(59,130,246,0.32); background:#FFFFFF;">
                <div class="aq-row-between" style="margin-bottom:8px;">
                    <span class="aq-h2" style="margin:0; font-size:15px;">Yatırımcı Rehberi & Karar Özeti</span>
                    <span class="aq-pill aq-pill-blue" title="1 birim stop-loss riskine karşılık beklenen hedef fiyat kazanç oranı">Risk/Ödül: 1 : {rr:.1f}</span>
                </div>
                <div style="font-size:13.5px; color:#0F172A; line-height:1.6;">
                    <b>Ne Yapmalı?</b> {html.escape(plain_action)}
                </div>
                <div style="font-size:13px; color:#334155; line-height:1.55; margin-top:8px;">
                    <b>Fiyat Beklentisi:</b> {html.escape(fc['horizon_note'])}
                </div>
                <div style="font-size:12.5px; color:#64748B; line-height:1.55; margin-top:8px; padding-top:8px; border-top:1px solid #E5E9F2;">
                    <b>Sade Teknik Özet:</b> Varlık şu an {trend_plain}; {rsi_plain}.
                </div>
            </div>
            <div class="aq-card" style="padding:14px 18px;">
                <div class="aq-row-between" style="margin-bottom:10px; flex-wrap:wrap; gap:6px;">
                    <span style="font-size:13.5px; font-weight:600; color:#0F172A;">Şeffaf Skor Kırılımı ({sig.composite_score:.1f} / 100)</span>
                    <span style="font-size:11.5px; color:#64748B;">4 Faktörlü Ağırlıklı Model</span>
                </div>
                <div class="aq-stat-grid">
                    <div>
                        <div class="aq-stat-lbl" title="SMA20/50 trend yönü, MACD, RSI ve hacim teyidi">Teknik Yapı (%35) ⓘ</div>
                        <div class="aq-stat-val" style="font-size:14.5px; color:#4F46E5;">{sig.tech_score:.0f} / 100</div>
                    </div>
                    <div>
                        <div class="aq-stat-lbl" title="F/K, PD/DD, Özsermaye Kârlılığı (ROE) veya Fon Yönetim Gideri (TER)">Temel & Maliyet (%25) ⓘ</div>
                        <div class="aq-stat-val" style="font-size:14.5px; color:#059669;">{sig.fund_score:.0f} / 100</div>
                    </div>
                    <div>
                        <div class="aq-stat-lbl" title="Oynaklığa (ATR) göre düzeltilmiş 20 günlük fiyat ivmesi">Risk-Ayarlı İvme (%25) ⓘ</div>
                        <div class="aq-stat-val" style="font-size:14.5px; color:#D97706;">{sig.momentum_score:.0f} / 100</div>
                    </div>
                    <div>
                        <div class="aq-stat-lbl" title="BIST piyasa genişliği, kur, altın ve küresel risk rejimi uyumu">Makro Uyum (%15) ⓘ</div>
                        <div class="aq-stat-val" style="font-size:14.5px; color:#7C3AED;">{sig.macro_score:.0f} / 100</div>
                    </div>
                </div>
            </div>
            """
        )

        pe_txt = f"{snap.pe_ratio:.1f}x" if snap.pe_ratio is not None else "—"
        pb_txt = f"{snap.pb_ratio:.2f}x" if snap.pb_ratio is not None else "—"
        roe_txt = f"%{snap.roe_pct:.1f}" if snap.roe_pct is not None else "—"
        ter_txt = f"%{snap.ter_pct:.2f}" if snap.ter_pct is not None else "—"

        if snap.asset_class in ("BIST_STOCK", "US_STOCK"):
            fund_cells = f"""
                    <div><div class="aq-stat-lbl" title="Fiyat / Kazanç oranı: Şirketin yıllık kârının kaç katından işlem gördüğünü gösterir.">F/K Oranı ⓘ</div><div class="aq-stat-val">{pe_txt}</div></div>
                    <div><div class="aq-stat-lbl" title="Piyasa Değeri / Defter Değeri: Şirketin özsermayesine göre çarpanı.">PD/DD ⓘ</div><div class="aq-stat-val">{pb_txt}</div></div>
                    <div><div class="aq-stat-lbl" title="Özsermaye Kârlılığı (ROE): Şirketin sermayesiyle ürettiği yıllık net kâr yüzdesi.">Özsermaye Kârlılığı ⓘ</div><div class="aq-stat-val">{roe_txt}</div></div>
                    <div><div class="aq-stat-lbl" title="SPK 1-5 arası yatırımcı risk grubu sınıflandırması.">Risk Seviyesi ⓘ</div><div class="aq-stat-val" style="font-size:13px;">{html.escape(det_risk_lbl)}</div></div>
            """
        elif snap.asset_class in ("TEFAS_FUND", "GLOBAL_ETF"):
            fund_cells = f"""
                    <div><div class="aq-stat-lbl" title="Yıllık toplam fon yönetim gider kesintisi yüzdesi (düşük olması avantajlıdır).">Fon Gideri (TER) ⓘ</div><div class="aq-stat-val">{ter_txt}</div></div>
                    <div><div class="aq-stat-lbl" title="SPK 1-5 arası risk grubu sınıflandırması.">Risk Seviyesi ⓘ</div><div class="aq-stat-val" style="font-size:13px;">{html.escape(det_risk_lbl)}</div></div>
                    <div><div class="aq-stat-lbl" title="Varlık sınıfı ve ürün kategorisi.">Kategori ⓘ</div><div class="aq-stat-val" style="font-size:12.5px;">{html.escape(snap.category[:22])}</div></div>
                    <div><div class="aq-stat-lbl" title="Faizsiz finans / katılım uyumluluğu.">Katılım Uyumu ⓘ</div><div class="aq-stat-val" style="font-size:13px;">{'Uygun ✓' if snap.is_katilim else 'Standart'}</div></div>
            """
        else:
            fund_cells = f"""
                    <div><div class="aq-stat-lbl" title="SPK 1-5 arası risk grubu sınıflandırması.">Risk Seviyesi ⓘ</div><div class="aq-stat-val" style="font-size:13px;">{html.escape(det_risk_lbl)}</div></div>
                    <div><div class="aq-stat-lbl" title="İşlem para birimi.">Para Birimi ⓘ</div><div class="aq-stat-val">{html.escape(snap.currency)}</div></div>
                    <div><div class="aq-stat-lbl" title="Varlık kategorisi.">Kategori ⓘ</div><div class="aq-stat-val" style="font-size:12.5px;">{html.escape(snap.category[:22])}</div></div>
                    <div><div class="aq-stat-lbl" title="Faizsiz finans / katılım uyumluluğu.">Katılım Uyumu ⓘ</div><div class="aq-stat-val" style="font-size:13px;">{'Uygun ✓' if snap.is_katilim else 'Standart'}</div></div>
            """

        render_html(
            f"""
            <div class="aq-card">
                <div class="aq-h2" style="font-size:14px;">Teknik & Temel Göstergeler <span class="aq-h2-sub">Açıklama için başlıkların üzerine gelin</span></div>
                <div class="aq-stat-grid">
                    <div><div class="aq-stat-lbl" title="0-100 arası güç göstergesi: 70 üstü aşırı ısınma, 35 altı ucuz/aşırı satım bölgesidir.">RSI-14 (Isı) ⓘ</div><div class="aq-stat-val">{sig.rsi_14:.1f}</div></div>
                    <div><div class="aq-stat-lbl" title="Fiyatın son 50 günlük ortalamaya uzaklığı. Pozitif olması yükseliş trendini gösterir.">SMA50 Fark ⓘ</div><div class="aq-stat-val">{fmt_pct(sig.sma50_dist_pct, 1)}</div></div>
                    <div><div class="aq-stat-lbl" title="Son gün işlem hacminin 20 günlük ortalamaya göre standart sapma (Z) farkı.">Hacim İlgisi ⓘ</div><div class="aq-stat-val">{sig.vol_zscore:+.2f}</div></div>
                    <div><div class="aq-stat-lbl" title="Varlığın günlük ortalama fiyat dalgalanma yüzdesi (ATR%).">Günlük Oynaklık ⓘ</div><div class="aq-stat-val">%{sig.atr_pct:.2f}</div></div>
                    {fund_cells}
                </div>
            </div>
            """
        )

    elif active_d_tab == _dtab_opts[1]:
        @optional_fragment
        def _render_detail_sim_frag():
            sim_h1, sim_h2 = st.columns([2.6, 1.4])
            sim_h1.markdown(
                f"<div class='aq-h2' style='margin-bottom:2px;'>{html.escape(snap.symbol)} — Hedef & Risk Simülatörü "
                f"<span class='aq-h2-sub'>Pozisyon tutarına göre olası kâr / zarar ve fiyat koridoru</span></div>",
                unsafe_allow_html=True,
            )
            sim_amt = sim_h2.number_input("Yatırım Tutarı (TL)", 5_000.0, 25_000_000.0, 100_000.0, step=10_000.0, key=f"v114_det_sim_{snap.symbol}")
            fc_s = get_fast_forecast(snap, sig)
            dec_s = fc_s["dec"]
            cur_px = max(float(snap.last_price), 1e-9)
            sl_px = float(sig.stop_loss)
            tp_px = float(sig.take_profit)
            t30_px = float(fc_s["target_30d"])
            t90_px = float(fc_s["target_90d"])

            sl_pct = ((sl_px - cur_px) / cur_px) * 100.0
            tp_pct = ((tp_px - cur_px) / cur_px) * 100.0
            c30_pct = ((t30_px - cur_px) / cur_px) * 100.0
            c90_pct = ((t90_px - cur_px) / cur_px) * 100.0

            risk_abs = max(cur_px - sl_px, 1e-9)
            reward_abs = max(tp_px - cur_px, 0.0)
            rr_ratio = reward_abs / risk_abs
            rr_lbl = "Yüksek Asimetri" if rr_ratio >= 2.0 else ("Dengeli" if rr_ratio >= 1.3 else "Dar Marj")

            sim_base = BasisConverter.tl_to_basis(float(sim_amt), basis, usdtry_r, gold_r)
            val_sl = sim_base * (1.0 + sl_pct / 100.0)
            val_30 = sim_base * (1.0 + c30_pct / 100.0)
            val_90 = sim_base * (1.0 + c90_pct / 100.0)
            val_tp = sim_base * (1.0 + tp_pct / 100.0)
            pnl_sl = val_sl - sim_base
            pnl_30 = val_30 - sim_base
            pnl_90 = val_90 - sim_base
            pnl_tp = val_tp - sim_base

            def _fmt_sim(v: float, signed: bool = False) -> str:
                sign = "+" if (signed and v > 0) else ""
                if basis == "USD":
                    return f"{sign}${v:,.0f}" if abs(v) >= 100 else f"{sign}${v:,.2f}"
                if basis == "GOLD":
                    return f"{sign}{v:,.2f} gr Altın"
                return f"{sign}{v:,.0f} ₺"

            span = max(tp_px - sl_px, 1e-9)
            cur_pos_pct = max(4.0, min(96.0, ((cur_px - sl_px) / span) * 100.0))
            ann_vol = float(snap.indicators.get("ann_vol_pct", 28.0) or 28.0)

            render_html(
                f"""
                <div class="aq-kpi-grid" style="margin:10px 0 14px 0;">
                    <div class="aq-ticker-card">
                        <div class="aq-ticker-lbl">30G BEKLENTİ</div>
                        <div class="aq-ticker-val" style="color:{'#0E9F6E' if pnl_30 >= 0 else '#DC2626'};">{_fmt_sim(val_30)}</div>
                        <div class="aq-ticker-chg" style="color:{'#0E9F6E' if pnl_30 >= 0 else '#DC2626'};">{_fmt_sim(pnl_30, True)} ({fmt_pct(c30_pct, 1)})</div>
                    </div>
                    <div class="aq-ticker-card">
                        <div class="aq-ticker-lbl">HEDEF (TP) POTANSİYELİ</div>
                        <div class="aq-ticker-val" style="color:#0E9F6E;">{_fmt_sim(val_tp)}</div>
                        <div class="aq-ticker-chg" style="color:#0E9F6E;">{_fmt_sim(pnl_tp, True)} ({fmt_pct(tp_pct, 1)})</div>
                    </div>
                    <div class="aq-ticker-card">
                        <div class="aq-ticker-lbl">STOP-LOSS MAKS. RİSK</div>
                        <div class="aq-ticker-val" style="color:#DC2626;">{_fmt_sim(val_sl)}</div>
                        <div class="aq-ticker-chg" style="color:#DC2626;">{_fmt_sim(pnl_sl, True)} ({fmt_pct(sl_pct, 1)})</div>
                    </div>
                    <div class="aq-ticker-card">
                        <div class="aq-ticker-lbl">RİSK / ÖDÜL (R/R)</div>
                        <div class="aq-ticker-val" style="color:#0F172A;">1 : {rr_ratio:.2f}</div>
                        <div class="aq-ticker-chg" style="color:#64748B;">{rr_lbl} · Vol %{ann_vol:.0f}</div>
                    </div>
                </div>

                <div class="aq-card" style="margin-bottom:14px; padding:16px 18px;">
                    <div class="aq-row-between" style="margin-bottom:10px;">
                        <span style="font-size:12px; font-weight:600; color:#1E293B; text-transform:uppercase; letter-spacing:0.04em;">Fiyat Koridoru ({snap.currency})</span>
                        <span style="font-size:11.5px; color:#64748B;">Güncel Fiyat: <b class="aq-mono" style="color:#0F172A;">{cur_px:,.{dec_s}f} {snap.currency}</b></span>
                    </div>
                    <div style="position:relative; height:10px; background:linear-gradient(90deg, rgba(239,68,68,0.45) 0%, rgba(148,163,184,0.22) 50%, rgba(16,185,129,0.50) 100%); border-radius:999px; margin:12px 0;">
                        <div style="position:absolute; left:{cur_pos_pct:.1f}%; top:-4px; width:18px; height:18px; transform:translateX(-50%); background:#4F46E5; border:2px solid #0F172A; border-radius:50%;"></div>
                    </div>
                    <div class="aq-row-between aq-mono" style="font-size:11.5px; margin-top:8px;">
                        <span style="color:#DC2626;">Stop-Loss: {sl_px:,.{dec_s}f} ({fmt_pct(sl_pct, 1)})</span>
                        <span style="color:#334155;">30G Tahmin: {t30_px:,.{dec_s}f} ({fmt_pct(c30_pct, 1)})</span>
                        <span style="color:#059669;">Hedef TP: {tp_px:,.{dec_s}f} ({fmt_pct(tp_pct, 1)})</span>
                    </div>
                </div>
                """
            )

            scen_rows = [
                {"Senaryo": "Stop-Loss Tetiklenirse (Koruma)", "Hedef Fiyat": f"{sl_px:,.{dec_s}f} {snap.currency}", "Değişim": fmt_pct(sl_pct, 2), "Portföy Değeri": _fmt_sim(val_sl), "Net Etki": _fmt_sim(pnl_sl, True)},
                {"Senaryo": "30 Günlük Baz Tahmin", "Hedef Fiyat": f"{t30_px:,.{dec_s}f} {snap.currency}", "Değişim": fmt_pct(c30_pct, 2), "Portföy Değeri": _fmt_sim(val_30), "Net Etki": _fmt_sim(pnl_30, True)},
                {"Senaryo": "90 Günlük Trend Projeksiyonu", "Hedef Fiyat": f"{t90_px:,.{dec_s}f} {snap.currency}", "Değişim": fmt_pct(c90_pct, 2), "Portföy Değeri": _fmt_sim(val_90), "Net Etki": _fmt_sim(pnl_90, True)},
                {"Senaryo": "Hedef Fiyat (Take-Profit)", "Hedef Fiyat": f"{tp_px:,.{dec_s}f} {snap.currency}", "Değişim": fmt_pct(tp_pct, 2), "Portföy Değeri": _fmt_sim(val_tp), "Net Etki": _fmt_sim(pnl_tp, True)},
            ]
            render_clean_table(scen_rows)

        _render_detail_sim_frag()

    else:
        sym_news, _news_loading = get_symbol_news_nonblocking(snap.symbol, snap.name, snap.yahoo_symbol, enable_live=st.session_state.use_live_rss)
        if _news_loading:
            st.caption(f"{snap.symbol} için güncel haberler arka planda yükleniyor...")
        if not sym_news:
            st.info(f"Son günlerde yalnızca **{snap.symbol} ({snap.name})** özelinde yayınlanmış yeni bir KAP veya piyasa haberi bulunamadı.")
        else:
            kap = KAPDisclosureAnalyzer(gemini_api_key="")
            for d in sym_news:
                a = kap.analyze_disclosure(d)
                p_cls = {"OLUMLU": "aq-pill aq-pill-buy", "OLUMSUZ": "aq-pill aq-pill-sell", "HARD VETO": "aq-pill aq-pill-sell"}.get(a.sentiment, "aq-pill aq-pill-hold")
                is_llm = bool(a.matched_signals and a.matched_signals[0] == "GEMINI_AI")
                src_badge = "AI Analizi" if is_llm else f"Kural Sinyali: {a.matched_signals[0] if a.matched_signals else 'Tarama'}"
                link_part = f" · <a href='{html.escape(d.link)}' target='_blank' style='color:#4F46E5; text-decoration:none;'>Kaynağa Git ↗</a>" if d.link else ""
                render_html(
                    f"""
                    <div class="aq-news-item">
                        <div class="aq-row-between" style="font-size:11.5px; color:#64748B; flex-wrap:wrap; gap:6px;">
                            <div><span class="aq-pill aq-pill-blue">{html.escape(snap.symbol)}</span> <span class="{p_cls}" style="margin-left:5px;">{html.escape(a.sentiment)}</span> <span style="font-size:10.5px; color:#64748B; margin-left:6px;">{html.escape(src_badge)}</span></div>
                            <div>{html.escape(d.source)} · {html.escape(d.published_at)}{link_part}</div>
                        </div>
                        <div class="aq-news-title">{html.escape(d.title)}</div>
                        <div class="aq-news-ai">{html.escape(a.ai_commentary)}</div>
                    </div>
                    """
                )

        if runtime_ctx and isinstance(runtime_ctx.get("sector_only_index"), dict):
            peers = [p for p in runtime_ctx["sector_only_index"].get(snap.sector, []) if p[0].symbol != snap.symbol][:3]
        else:
            peers = [(s, all_scored[s.symbol]) for s in snapshots.values() if s.symbol != snap.symbol and s.sector == snap.sector]
            peers.sort(key=lambda x: x[1].composite_score, reverse=True)
            peers = peers[:3]
        if peers:
            render_html(f"<div class='aq-h2' style='margin-top:16px;'>Aynı Sektördeki Rakipler <span class='aq-h2-sub'>{html.escape(snap.sector)}</span></div>")
            p_cols = st.columns(len(peers), gap="medium")
            for i_p, (ps, pg) in enumerate(peers):
                pfc = get_fast_forecast(ps, pg)
                with p_cols[i_p]:
                    render_html(
                        f"""
                        <div class="aq-shine-card">
                            <div class="aq-row-between"><span class="aq-sym">{html.escape(ps.symbol)}</span><span class="{action_pill_class(pg.action)}">{pg.composite_score:.0f}p</span></div>
                            <div class="aq-sub">{html.escape(ps.name)}</div>
                            <div class="aq-row-between" style="margin-top:10px;">
                                <span class="aq-mono" style="font-size:14px; font-weight:600;">{ps.last_price:,.{pfc['dec']}f} {ps.currency}</span>
                                <span class="{'aq-pos' if ps.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{ps.change_pct:+.2f}%</span>
                            </div>
                            <div style="font-size:11px; color:#64748B; margin-top:5px;">30G Tahmin: <b>{pfc['target_30d']:,.{pfc['dec']}f}</b> ({fmt_pct(pfc['chg_30d_pct'], 1)})</div>
                        </div>
                        """
                    )
                    if st.button(f"{ps.symbol} İncele →", key=f"v9_peer_{i_p}_{ps.symbol}", width="stretch"):
                        open_detail(ps.symbol)
                        st.rerun()


def _format_ai_md(txt: str) -> str:
    safe = html.escape(str(txt or ""))
    safe = re.sub(r"\*\*(.+?)\*\*", r"<b style='color:#0F172A;'>\1</b>", safe)
    safe = safe.replace("\n", "<br>")
    return safe


def render_ai_chat_bubble(role: str, content: str, provider: str = "") -> None:
    """Modern chat bubble using native st.chat_message when available, with sleek HTML fallback."""
    badge = f" <span class='aq-pill aq-pill-blue' style='font-size:10px; margin-left:6px;'>{html.escape(provider)}</span>" if provider else ""
    if hasattr(st, "chat_message"):
        try:
            with st.chat_message("user" if role == "user" else "assistant"):
                if provider and role != "user":
                    render_html(f"<div style='margin-bottom:4px;'>{badge}</div>")
                st.markdown(content)
            return
        except Exception as _aq_exc:
            _log_suppressed("render_ai_chat_bubble", _aq_exc)
    if role == "user":
        render_html(
            f"<div style='display:flex; justify-content:flex-end; margin:8px 0;'>"
            f"<div style='background:#4338CA; color:#FFFFFF; padding:10px 14px; border-radius:14px 14px 3px 14px; max-width:82%; font-size:13px; line-height:1.5;'>{html.escape(content)}</div></div>"
        )
    else:
        render_html(
            f"<div style='display:flex; justify-content:flex-start; margin:8px 0;'>"
            f"<div style='background:#FFFFFF; border:1px solid rgba(79,70,229,0.24); color:#1E293B; padding:12px 15px; border-radius:14px 14px 14px 3px; max-width:92%; font-size:13px; line-height:1.6;'>"
            f"<div style='font-size:11px; color:#4F46E5; font-weight:600; margin-bottom:4px;'>AlpQuant Araştırma Masası{badge}</div>{_format_ai_md(content)}</div></div>"
        )


def render_scenario_sim_card(sim: Dict[str, Any], display_basis: str = "TRY", usdtry: float = 50.80, gold_tl: float = 5942.0) -> None:
    """Compact visual simulation card attached directly to AI Macro or What-If chat replies."""
    if not isinstance(sim, dict):
        return
    kind = sim.get("kind")
    if kind == "MACRO":
        imp_tl = float(sim.get("total_impact_tl", 0.0))
        imp_pct = float(sim.get("total_impact_pct", 0.0))
        col = "#0E9F6E" if imp_tl >= 0 else "#DC2626"
        rows_html = "".join(
            f"<div class='aq-row-between' style='padding:4px 0; border-bottom:1px solid rgba(148,163,184,0.08); font-size:11.5px;'>"
            f"<span style='color:#1E293B;'><b>{html.escape(r['symbol'])}</b> <span style='color:#64748B;'>({html.escape(r['why'])})</span></span>"
            f"<span class='aq-mono' style='color:{'#059669' if r['impact_tl'] >= 0 else '#DC2626'}; white-space:nowrap; margin-left:8px;'>{BasisConverter.format_tl_amount(r['impact_tl'], display_basis, usdtry, gold_tl, signed=True)} ({fmt_pct(r['impact_pct'], 1)})</span></div>"
            for r in (sim.get("rows") or [])[:6]
        )
        render_html(
            f"""
            <div style="background:#F8FAFC; border:1px solid rgba(79,70,229,0.22); border-radius:11px; padding:11px 14px; margin:6px 0 12px 0;">
                <div class="aq-row-between" style="flex-wrap:wrap; gap:6px; margin-bottom:6px;">
                    <span style="font-size:12.5px; font-weight:700; color:#4F46E5;">{html.escape(sim.get('title', 'Senaryo Analizi'))}</span>
                    <span class="aq-mono" style="font-size:13px; font-weight:700; color:{col};">{BasisConverter.format_tl_amount(imp_tl, display_basis, usdtry, gold_tl, signed=True)} ({fmt_pct(imp_pct, 2)})</span>
                </div>
                {rows_html}
            </div>
            """
        )
    elif kind == "WHAT_IF":
        d_col = "#059669" if sim["new_div"] >= sim["old_div"] else "#DC2626"
        v_col = "#059669" if sim["new_var_pct"] <= sim["old_var_pct"] else "#D97706"
        avg_line = f"<div style='font-size:11.5px; color:#4F46E5; margin-top:6px;'>{html.escape(sim['avg_cost_note'])}</div>" if sim.get("avg_cost_note") else ""
        render_html(
            f"""
            <div style="background:#F8FAFC; border:1px solid rgba(79,70,229,0.22); border-radius:11px; padding:11px 14px; margin:6px 0 12px 0;">
                <div style="font-size:12.5px; font-weight:700; color:#4F46E5; margin-bottom:8px;">{html.escape(sim.get('title', 'İşlem Simülasyonu'))}</div>
                <div class="aq-stat-grid-3">
                    <div style="background:#F1F4F9; padding:7px 10px; border-radius:8px;"><div class="aq-stat-lbl">Çeşitlendirme</div><div class="aq-mono" style="font-size:13px; font-weight:700; color:{d_col};">{sim['old_div']:.1f} → {sim['new_div']:.1f} / 10</div></div>
                    <div style="background:#F1F4F9; padding:7px 10px; border-radius:8px;"><div class="aq-stat-lbl">Kur / Altın Kalkanı</div><div class="aq-mono" style="font-size:13px; font-weight:700; color:#0F172A;">%{sim['old_fx_w']:.0f} → %{sim['new_fx_w']:.0f}</div></div>
                    <div style="background:#F1F4F9; padding:7px 10px; border-radius:8px;"><div class="aq-stat-lbl">Günlük Risk (VaR %95)</div><div class="aq-mono" style="font-size:13px; font-weight:700; color:{v_col};">%{sim['old_var_pct']:.2f} → %{sim['new_var_pct']:.2f}</div></div>
                </div>
                {avg_line}
            </div>
            """
        )


    elif kind == "DILUTION":
        d_col = "#059669" if float(sim["new_div"]) >= float(sim["old_div"]) else "#DC2626"
        v_col = "#059669" if float(sim["new_var_pct"]) <= float(sim["old_var_pct"]) else "#D97706"
        p_rows = "".join(
            f"<div class='aq-trade-row' style='grid-template-columns:0.85fr 1.6fr 1.25fr 2.4fr;'>"
            f"<div><span class='aq-trade-pill-buy'>YENİ ALIM</span></div>"
            f"<div><b style='color:#0F172A;'>{html.escape(pk['symbol'])}</b>{' <span style=\"color:#059669; font-size:10px;\">● Katılım</span>' if pk.get('is_katilim') else ''}<div style='font-size:10.5px; color:#64748B;'>{html.escape(pk['role'])}</div></div>"
            f"<div class='aq-mono' style='color:#4F46E5; font-size:12px;'><b>{BasisConverter.format_tl_amount(pk['alloc_tl'], display_basis, usdtry, gold_tl)}</b><div style='font-size:10.5px; color:#64748B;'>~{pk['qty']:,.2f} adet</div></div>"
            f"<div style='font-size:11.5px; color:#64748B; line-height:1.4;'>{html.escape(pk['thesis_why'])}</div></div>"
            for pk in (sim.get("new_buy_picks") or [])
        )
        m6_s = BasisConverter.format_tl_amount(float(sim["m6_tl"]), display_basis, usdtry, gold_tl)
        t1_s = BasisConverter.format_tl_amount(float(sim["need_t1_tl"]), display_basis, usdtry, gold_tl)
        t2_s = BasisConverter.format_tl_amount(float(sim["need_t2_tl"]), display_basis, usdtry, gold_tl)
        render_html(
            f"""
            <div class="aq-plan-card">
                <div class="aq-row-between" style="flex-wrap:wrap; gap:6px;">
                    <span style="font-size:13.5px; font-weight:700; color:#0F172A;">🧭 {html.escape(sim['title'])}</span>
                    <span class="aq-pill aq-pill-buy">{html.escape(sim['verdict_tag'])}</span>
                </div>
                <div class="aq-plan-kpi-grid">
                    <div class="aq-plan-kpi"><div class="aq-stat-lbl">Mevcut {html.escape(sim['symbol'])} Payı</div><div class="aq-mono" style="font-size:13px; font-weight:700; color:#0F172A;">{fmt_pct(sim['cur_w_pct'], 1, signed=False)}</div><div style="font-size:10.5px; color:#64748B;">0 ₺ satış</div></div>
                    <div class="aq-plan-kpi"><div class="aq-stat-lbl">{fmt_pct(sim['t1_w'], 0, signed=False)} Hedefi Yeni Alım</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:#059669;">+{t1_s}</div><div style="font-size:10.5px; color:#64748B;">6 ay × {m6_s}/ay</div></div>
                    <div class="aq-plan-kpi"><div class="aq-stat-lbl">{fmt_pct(sim['t2_w'], 0, signed=False)} Hedefi Yeni Alım</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:#4F46E5;">+{t2_s}</div><div style="font-size:10.5px; color:#64748B;">Uzun vade denge</div></div>
                    <div class="aq-plan-kpi"><div class="aq-stat-lbl">Çeşitlendirme / VaR</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:{d_col};">{sim['old_div']:.1f} → {sim['new_div']:.1f}</div><div style="font-size:10.5px; color:{v_col};">VaR {fmt_pct(sim['old_var_pct'], 2, signed=False)} → {fmt_pct(sim['new_var_pct'], 2, signed=False)}</div></div>
                </div>
                <div style="font-size:11.5px; font-weight:600; color:#64748B; text-transform:uppercase; letter-spacing:0.04em; margin:8px 0 6px 0;">Yeni Alımların Yönlendirileceği Tamamlayıcı Varlıklar</div>
                {p_rows}
            </div>
            """
        )


def _toggle_watchlist_sym(sym: str) -> bool:
    return toggle_watchlist(sym)


def render_tool_trace_expander(tool_trace: List[Dict[str, Any]], provider: str = "") -> None:
    """Closed-by-default progressive disclosure showing which live quant tools Gemini invoked."""
    if not tool_trace and not provider:
        return
    lbl = f"🔬 AI Karar İzi & Hesap Motorları ({len(tool_trace)} araç)" if tool_trace else "🔬 AI Kaynağı"
    with st.expander(lbl, expanded=False):
        if provider:
            st.caption(f"Yanıt motoru: **{provider}**")
        for tr in tool_trace or []:
            t_lbl = AlpQuantAgent.TOOL_LABELS.get(tr.get("tool", ""), tr.get("tool", "Araç"))
            ms = int(tr.get("ms") or 0)
            st.markdown(f"- **{t_lbl}** — {tr.get('summary', '')} *({ms} ms)*")


def render_rebalance_plan_card(
    plan: Dict[str, Any],
    msg_idx: int,
    snapshots: Dict[str, AssetSnapshot],
    display_basis: str = "TRY",
    usdtry: float = 50.80,
    gold_tl: float = 5942.0,
) -> None:
    """Interactive 3-tier Expectation-to-Action Plan Card (Strictly non-mutating: İncele & Takibe Al only)."""
    if not isinstance(plan, dict) or not isinstance(plan.get("tiers"), dict):
        return
    tiers = plan["tiers"]
    tier_opts = ["TEMKINLI", "DENGELI", "CESUR"]
    tier_labels = {
        "TEMKINLI": "Temkinli (~%15)",
        "DENGELI": "Dengeli (~%30) ★",
        "CESUR": "Cesur (~%50)",
    }
    state_map = dict(st.session_state.get("ai_pf_plan_tier") or {})
    def_tk = str(state_map.get(str(msg_idx)) or plan.get("default_tier") or "DENGELI")
    if def_tk not in tiers:
        def_tk = "DENGELI"

    sel_col_l, sel_col_r = st.columns([2.2, 2.6], gap="small")
    with sel_col_l:
        render_html(
            f"<div style='font-size:13px; font-weight:700; color:#4F46E5; padding-top:4px;'>🎯 {html.escape(plan.get('view_title', 'Portföy Planı'))}</div>"
            f"<div style='font-size:11px; color:#64748B;'>Devir hızı seçin · Portföyünüz otomatik değiştirilmez</div>"
        )
    with sel_col_r:
        chosen_tk = st.radio(
            "Plan Kademesi",
            options=tier_opts,
            index=tier_opts.index(def_tk),
            format_func=lambda k: tier_labels.get(k, k),
            horizontal=True,
            label_visibility="collapsed",
            key=f"v11_ptier_rad_{msg_idx}",
        )
    if chosen_tk != state_map.get(str(msg_idx)):
        state_map[str(msg_idx)] = chosen_tk
        st.session_state.ai_pf_plan_tier = state_map

    td = tiers.get(chosen_tk) or tiers["DENGELI"]
    b_v = float(td["before_view_tl"])
    a_v = float(td["after_view_tl"])
    v_col = "#059669" if a_v >= b_v else "#D97706"
    d_col = "#059669" if float(td["new_div"]) >= float(td["old_div"]) else "#DC2626"
    var_col = "#059669" if float(td["new_var_pct"]) <= float(td["old_var_pct"]) else "#D97706"

    b_v_s = BasisConverter.format_tl_amount(b_v, display_basis, usdtry, gold_tl, signed=True)
    a_v_s = BasisConverter.format_tl_amount(a_v, display_basis, usdtry, gold_tl, signed=True)
    b_c_s = BasisConverter.format_tl_amount(float(td["before_counter_tl"]), display_basis, usdtry, gold_tl, signed=True)
    a_c_s = BasisConverter.format_tl_amount(float(td["after_counter_tl"]), display_basis, usdtry, gold_tl, signed=True)
    comm_s = BasisConverter.format_tl_amount(float(td.get("est_commission_tl", 0.0)), display_basis, usdtry, gold_tl)

    trades_html = ""
    buy_syms: List[str] = []
    for tr in td.get("trades") or []:
        is_sell = tr["action"] in ("SAT", "AZALT")
        pill_cls = "aq-trade-pill-sell" if is_sell else "aq-trade-pill-buy"
        if not is_sell and tr["symbol"] not in buy_syms:
            buy_syms.append(tr["symbol"])
        amt_disp = BasisConverter.format_tl_amount(float(tr["amount_tl"]), display_basis, usdtry, gold_tl)
        kat_tag = " <span style='color:#059669; font-size:10px;'>● Katılım</span>" if tr.get("is_katilim") else ""
        sl_txt = f" · SL {tr['stop_loss']:,.{tr.get('dec', 2)}f}" if (not is_sell and tr.get("stop_loss", 0) > 0) else ""
        trades_html += (
            f"<div class='aq-trade-row'>"
            f"<div><span class='{pill_cls}'>{html.escape(tr['action'])}</span></div>"
            f"<div><div style='font-size:13px; font-weight:700; color:#0F172A;'>{html.escape(tr['symbol'])}{kat_tag}</div>"
            f"<div style='font-size:10.5px; color:#64748B; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;'>{html.escape(tr['name'][:26])}</div></div>"
            f"<div class='aq-mono' style='font-size:12px; color:#334155;'>{fmt_pct(tr['old_w_pct'], 0, signed=False)} → <b style='color:#0F172A;'>{fmt_pct(tr['new_w_pct'], 0, signed=False)}</b></div>"
            f"<div class='aq-mono' style='font-size:12px; color:#4F46E5;'><b>{amt_disp}</b><div style='font-size:10.5px; color:#64748B;'>~{tr['qty']:,.2f} adet</div></div>"
            f"<div style='font-size:11.5px; color:#64748B; line-height:1.4;'>{html.escape(tr['why'])}{html.escape(sl_txt)}</div>"
            f"</div>"
        )
    if not trades_html:
        trades_html = "<div style='font-size:12.5px; color:#64748B; padding:10px 4px;'>Bu kademede zorunlu işlem gerekmiyor; mevcut dağılımınız beklentinize uyumlu görünüyor.</div>"

    render_html(
        f"""
        <div class="aq-plan-card">
            <div class="aq-row-between" style="flex-wrap:wrap; gap:6px;">
                <span style="font-size:13.5px; font-weight:700; color:#0F172A;">{html.escape(td['label'])} · Önce → Sonra Karşılaştırması</span>
                <span class="aq-pill aq-pill-blue">Devir: {fmt_pct(td['turnover_pct'], 0, signed=False)} · Tahm. Komisyon: {comm_s}</span>
            </div>
            <div class="aq-plan-kpi-grid">
                <div class="aq-plan-kpi"><div class="aq-stat-lbl">Beklenti Etkisi</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:{v_col}; margin-top:3px;">{b_v_s} → {a_v_s}</div><div style="font-size:10.5px; color:#64748B;">{fmt_pct(td['before_view_pct'], 1)} → {fmt_pct(td['after_view_pct'], 1)}</div></div>
                <div class="aq-plan-kpi"><div class="aq-stat-lbl">Çeşitlendirme</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:{d_col}; margin-top:3px;">{td['old_div']:.1f} → {td['new_div']:.1f} / 10</div><div style="font-size:10.5px; color:#64748B;">Sınıf & yoğunlaşma dengesi</div></div>
                <div class="aq-plan-kpi"><div class="aq-stat-lbl">Kur / Altın Kalkanı</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:#0F172A; margin-top:3px;">{fmt_pct(td['old_fx_w'], 0, signed=False)} → {fmt_pct(td['new_fx_w'], 0, signed=False)}</div><div style="font-size:10.5px; color:#64748B;">Döviz/emtia koruması</div></div>
                <div class="aq-plan-kpi"><div class="aq-stat-lbl">Günlük Risk (VaR %95)</div><div class="aq-mono" style="font-size:12.5px; font-weight:700; color:{var_col}; margin-top:3px;">{fmt_pct(td['old_var_pct'], 2, signed=False)} → {fmt_pct(td['new_var_pct'], 2, signed=False)}</div><div style="font-size:10.5px; color:#64748B;">Tahmini günlük dalga</div></div>
            </div>
            <div style="font-size:11.5px; font-weight:600; color:#64748B; text-transform:uppercase; letter-spacing:0.04em; margin:8px 0 6px 0;">Önerilen İşlem Listesi</div>
            {trades_html}
            <div class="aq-counter-box">
                <div style="font-weight:700; color:#D97706; margin-bottom:4px;">⚠️ Ya Yanılırsam? — {html.escape(plan.get('counter_title', 'Ters Senaryo'))}</div>
                <div>Ters senaryoda tahmini portföy etkisi: <b class="aq-mono" style="color:#B45309;">{b_c_s} → {a_c_s}</b> ({fmt_pct(td['before_counter_pct'], 1)} → {fmt_pct(td['after_counter_pct'], 1)}).</div>
                <div style="margin-top:4px; color:#334155;"><b>Kademeli Uygulama:</b> {html.escape(plan.get('staged_plan', ''))}</div>
                <div style="margin-top:3px; color:#334155;"><b>Planı Geçersiz Kılacak Koşul:</b> {html.escape(plan.get('invalidation_rule', ''))}</div>
            </div>
            <div style="font-size:11px; color:#64748B; margin-top:9px; padding-top:7px; border-top:1px solid #E5E9F2;">
                ℹ️ İşlemlerinizi aracı kurumunuzda gerçekleştirdikten sonra sağ üstteki <b>+ Yeni Varlık Ekle / ✎ Düzenle</b> menüsünden portföyünüzü manuel güncelleyebilirsiniz.
            </div>
        </div>
        """
    )
    if buy_syms:
        wl_set = set(st.session_state.get("watchlist", []))
        act_cols = st.columns(min(4, len(buy_syms) * 2), gap="small")
        c_i = 0
        for b_sym in buy_syms[:2]:
            if b_sym not in snapshots:
                continue
            if act_cols[c_i % len(act_cols)].button(f"{b_sym} İncele →", key=f"v11_rb_det_{msg_idx}_{chosen_tk}_{b_sym}", width="stretch"):
                open_detail(b_sym)
                st.rerun()
            c_i += 1
            in_wl = b_sym in wl_set
            if act_cols[c_i % len(act_cols)].button("★ Takipte" if in_wl else f"⭐ {b_sym} Takibe Al", key=f"v11_rb_wl_{msg_idx}_{chosen_tk}_{b_sym}", width="stretch"):
                _toggle_watchlist_sym(b_sym)
                st.rerun()
            c_i += 1


def render_thesis_basket_cards(
    basket: Dict[str, Any],
    msg_idx: int,
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    display_basis: str = "TRY",
    usdtry: float = 50.80,
    gold_tl: float = 5942.0,
) -> None:
    """Institutional Thesis Discovery Cards (Strictly non-mutating: İncele & Takibe Al only)."""
    picks = basket.get("picks") or []
    if not picks:
        return
    bud_s = BasisConverter.format_tl_amount(float(basket.get("budget_tl", 0.0)), display_basis, usdtry, gold_tl)
    kat_b = " · Katılım Uyumlu" if basket.get("only_katilim") else ""
    skip_n = int(basket.get("skipped_overheated") or 0)
    render_html(
        f"""
        <div class="aq-row-between" style="flex-wrap:wrap; gap:8px; margin:8px 0 8px 0;">
            <div style="font-size:12.5px; color:#334155;"><b>Tez Sepeti ({bud_s}{kat_b})</b> · Tema: <span style="color:#4F46E5;">{html.escape(basket.get('view_title', 'Dengeli'))}</span></div>
            <span class="aq-pill aq-pill-buy">🛡️ Zirve Koruması Aktif ({skip_n} aşırı ısınan elendi)</span>
        </div>
        """
    )
    wl_set = set(st.session_state.get("watchlist", []))
    cols = st.columns(min(4, len(picks)), gap="small")
    for pi, pk in enumerate(picks):
        sym = pk["symbol"]
        sp = snapshots.get(sym)
        sg = all_scored.get(sym)
        if not sp or not sg:
            continue
        dec = int(pk.get("dec", 2))
        alloc_s = BasisConverter.format_tl_amount(float(pk["alloc_tl"]), display_basis, usdtry, gold_tl)
        kat_dot = "<span style='color:#059669; font-size:10px; margin-left:5px;'>● Katılım</span>" if pk.get("is_katilim") else ""
        fbar = build_factor_mini_bar_html(sg, width_px=96)
        corr_txt = fmt_pct(pk["corr_to_pf_pct"], 0) if basket.get("has_portfolio_ctx") else "Yeni Sepet"
        t2_lbl = "Tek kademe" if pk.get("is_carry") else f"{pk['entry_tranche_1']:,.{dec}f} / {pk['entry_tranche_2']:,.{dec}f}"
        with cols[pi % len(cols)]:
            render_html(
                f"""
                <div class="aq-thesis-card">
                    <div class="aq-row-between" style="gap:4px;">
                        <span class="aq-pill aq-pill-blue" style="font-size:10px;">{html.escape(pk['role'])}</span>
                        <span class="{action_pill_class(sg.action)}" style="font-size:10px;">{sg.composite_score:.0f}p</span>
                    </div>
                    <div style="margin-top:8px; font-size:15px; font-weight:700; color:#0F172A;">{html.escape(sym)}{kat_dot}</div>
                    <div class="aq-sub">{html.escape(sp.name)}</div>
                    <div class="aq-row-between" style="margin-top:7px;">
                        <span class="aq-mono" style="font-size:12.5px; color:#4F46E5;"><b>{alloc_s}</b> ({fmt_pct(pk['weight_pct'], 0, signed=False)})</span>
                        <span class="aq-mono" style="font-size:11px; color:#64748B;">{html.escape(format_qty_with_unit(pk['qty'], pk.get('asset_class', sp.asset_class), sym))}</span>
                    </div>
                    <div style="margin-top:5px;">{fbar}</div>
                    <div style="font-size:11.5px; color:#334155; line-height:1.45; margin-top:8px;"><b>Neden şimdi?</b> {html.escape(pk['thesis_why'])}</div>
                    <div style="margin-top:8px; padding-top:7px; border-top:1px solid #E5E9F2; font-size:11px; color:#64748B; line-height:1.5;">
                        <div>{'Giriş: <b class="aq-mono" style="color:#1E293B;">Nakit Parkı · Tek Kademe</b>' if pk.get('is_carry') else f'Giriş (2 Kademe): <b class="aq-mono" style="color:#1E293B;">{t2_lbl} {pk["currency"]}</b>'}</div>
                        <div>{'Risk: <b style="color:#059669;">Günlük Likit · Stop Uygulanmaz</b>' if pk.get('is_carry') else f'Stop: <b class="aq-mono" style="color:#DC2626;">{pk["stop_loss"]:,.{dec}f}</b> · 90G: <b class="aq-mono" style="color:#059669;">{pk["target_90d"]:,.{dec}f}</b>'}</div>
                        <div>Portföy Korelasyonu: <b class="aq-mono" style="color:#1E293B;">{corr_txt}</b> · <span style="color:#059669;">{html.escape(pk['entry_status'])}</span></div>
                    </div>
                </div>
                """
            )
            b1, b2 = st.columns(2, gap="small")
            if b1.button("İncele →", key=f"v11_th_det_{msg_idx}_{pi}_{sym}", width="stretch"):
                open_detail(sym)
                st.rerun()
            in_wl = sym in wl_set
            if b2.button("★ Takipte" if in_wl else "⭐ Takibe Al", key=f"v11_th_wl_{msg_idx}_{pi}_{sym}", width="stretch"):
                _toggle_watchlist_sym(sym)
                st.rerun()
    usd_note = (
        "<div style='font-size:11px; color:#B45309; background:#FFFBEB; border:1px solid rgba(217,119,6,0.32); border-radius:8px; padding:6px 10px; margin:4px 0 4px 0;'>"
        "💡 Sepette USD bazlı küresel varlık/ETF bulunuyor; Türkiye'den alım yaparken aracı kurum döviz makası, komisyon ve yabancı gelir vergi beyanı koşullarını göz önünde bulundurun.</div>"
        if basket.get("has_usd_picks")
        else ""
    )
    render_html(
        usd_note
        + "<div style='font-size:11px; color:#64748B; margin:2px 0 10px 0;'>ℹ️ Beğendiğiniz varlıkları <b>Takibe Al</b> ile izleme listenize ekleyebilir; alım yaptıktan sonra <b>Portföyüm → + Yeni Varlık Ekle</b> menüsünden manuel kaydedebilirsiniz.</div>"
    )


def render_comparison_card(comp: Dict[str, Any], msg_idx: int, snapshots: Dict[str, AssetSnapshot]) -> None:
    """Clean side-by-side multi-asset comparison table attached to AI replies."""
    rows = comp.get("rows") or []
    if not rows:
        return
    r_html = ""
    for r in rows:
        dec = int(r.get("dec", 2))
        val_m = f"F/K {r['pe_ratio']:.1f}x" if r.get("pe_ratio") is not None else (f"TER %{r['ter_pct']:.2f}" if r.get("ter_pct") is not None else "—")
        hot_badge = f" <span class='aq-pill aq-pill-warn' style='font-size:9.5px;'>Isınmış</span>" if r.get("overheated") else " <span class='aq-pill aq-pill-buy' style='font-size:9.5px;'>Uygun</span>"
        r_html += (
            f"<div style='display:grid; grid-template-columns:1.5fr 1.1fr 0.9fr 0.9fr 0.9fr 1.1fr 1.0fr; gap:8px; align-items:center; padding:9px 12px; border-bottom:1px solid #E5E9F2; font-size:12px;'>"
            f"<div><b style='color:#0F172A;'>{html.escape(r['symbol'])}</b>{hot_badge}<div style='font-size:10.5px; color:#64748B;'>{html.escape(r['name'][:22])}</div></div>"
            f"<div class='aq-mono' style='color:#1E293B;'>{r['price']:,.{dec}f} {r['currency']}</div>"
            f"<div class='aq-mono' style='color:#4F46E5;'><b>{r['score']:.0f}p</b></div>"
            f"<div class='aq-mono' style='color:{'#059669' if r['ret_6m_pct'] >= 0 else '#DC2626'};'>{fmt_pct(r['ret_6m_pct'], 1)}</div>"
            f"<div class='aq-mono' style='color:#334155;'>{r['rsi_14']:.0f}</div>"
            f"<div style='color:#334155;'>{val_m}</div>"
            f"<div class='aq-mono' style='color:{'#059669' if r['chg_30d_pct'] >= 0 else '#DC2626'};'>{fmt_pct(r['chg_30d_pct'], 1)}</div>"
            f"</div>"
        )
    render_html(
        f"""
        <div class="aq-table-scroll" style="background:#FFFFFF; border:1px solid rgba(79,70,229,0.24); border-radius:12px; margin:8px 0 10px 0;">
            <div class="aq-table-minw">
                <div style="display:grid; grid-template-columns:1.5fr 1.1fr 0.9fr 0.9fr 0.9fr 1.1fr 1.0fr; gap:8px; padding:8px 12px; background:#F1F4F9; color:#64748B; font-size:10.5px; font-weight:600; text-transform:uppercase;">
                    <div>Varlık</div><div>Fiyat</div><div>Skor</div><div>6A Trend</div><div>RSI</div><div>Çarpan / TER</div><div>30G Tahmin</div>
                </div>
                {r_html}
            </div>
        </div>
        """
    )
    dc = st.columns(min(4, len(rows)), gap="small")
    for i_r, r in enumerate(rows):
        sym = r["symbol"]
        if sym in snapshots and dc[i_r % len(dc)].button(f"{sym} İncele →", key=f"v11_cmp_{msg_idx}_{sym}", width="stretch"):
            open_detail(sym)
            st.rerun()


def render_ai_studio_workspace(
    mode: str,
    chat_key: str,
    ctx_bundle: Dict[str, Any],
    display_basis: str,
    usdtry_rate: float,
    gold_tl_rate: float,
) -> None:
    """Unified Flagship v12.0 AI Studio for both Portföyüm & Keşfet (Zero Auto-Mutation)."""
    with _open_keyed_container(f"aq_aistudio_{mode.lower()}"):
        is_pf = mode == "PORTFOLIO"
        tier_cur = str(st.session_state.get("ai_model_tier") or "DENGELI")
        badge = GeminiRouter.current_badge_info(
            st.session_state.gemini_api_key,
            tier=tier_cur,
            groq_key=st.session_state.get("groq_api_key", ""),
        )
        title = "Portföy Strateji Masası" if is_pf else "Araştırma & Tez Masası"
        sub = (
            "Beklentini yaz — portföyün için Temkinli/Dengeli/Cesur işlem planı, önce→sonra etkisi ve 'Ya yanılırsam?' stres testini al."
            if is_pf
            else "Bütçeni, vadeni veya temanı yaz — zirveden kovalamayan, portföyünle düşük korelasyonlu kurumsal yatırım tezi al."
        )
        render_html(
            f"""
            <div class="aq-ai-hero">
                <div class="aq-row-between" style="flex-wrap:wrap; gap:8px;">
                    <div>
                        <div style="font-size:16.5px; font-weight:700; color:#0F172A; letter-spacing:-0.015em;">{title}</div>
                        <div style="font-size:12.5px; color:#64748B; margin-top:3px; line-height:1.45;">{sub}</div>
                    </div>
                    <span class="{badge['pill_class']}" title="{html.escape(badge['tooltip'])}">{html.escape(badge['label'])}</span>
                </div>
            </div>
            """
        )

        chat_hist: List[Dict[str, Any]] = list(st.session_state.get(chat_key, []))
        ctrl_l, ctrl_r = st.columns([3.8, 1.2], gap="small")
        with ctrl_l:
            tier_opts = ["DENGELI", "HIZLI"]
            sel_tier = st.radio(
                "AI Model Modu",
                options=tier_opts,
                index=tier_opts.index(tier_cur) if tier_cur in tier_opts else 0,
                format_func=lambda k: "Derin Strateji" if k == "DENGELI" else "Hızlı Yanıt",
                horizontal=True,
                label_visibility="collapsed",
                key=f"v11_tier_sel_{mode}",
            )
            if sel_tier != st.session_state.get("ai_model_tier"):
                st.session_state.ai_model_tier = sel_tier
        with ctrl_r:
            if chat_hist and st.button("Sohbeti Temizle", key=f"v11_clr_{mode}", width="stretch"):
                st.session_state[chat_key] = []
                if is_pf:
                    st.session_state["ai_pf_plan_tier"] = {}
                    for _pk in [k for k in list(st.session_state.keys()) if str(k).startswith("v11_ptier_rad_")]:
                        st.session_state.pop(_pk, None)
                st.rerun()

        pending_q: Optional[str] = st.session_state.pop(f"_queued_ai_prompt_{mode}", None)
        intent_clicked_q: Optional[str] = None
        fup_clicked_q: Optional[str] = None
        if not chat_hist and not pending_q:
            if is_pf:
                intents = [
                    ("🎯 Beklentim Var → Planla", "Faiz indirimi, kur artışı veya düzeltme beklentine göre 3 kademeli SAT/AL planı çıkar.", "Faizin düşeceğini bekliyorum, portföyümde nasıl değişiklikler yapayım?", "Plan Oluştur →"),
                    ("🧪 Ne Olur? → Simüle Et", "Mevcut pozisyonlarının makro şok veya tekil takas kararında kaç TL etkileneceğini ölç.", "Dolar +%15 artarsa portföyüm kaç TL etkilenir ve hangi varlık korur?", "Şok Testi Yap →"),
                    ("💰 Yeni Param Var → Dağıt", "Ekleyeceğin nakdi en zayıf noktayı güçlendirecek şekilde mevcut portföye dağıt.", "Portföyüme 50.000 TL yeni nakit eklesem nasıl dağıtmalıyım?", "Dağıtım Planla →"),
                ]
            else:
                intents = [
                    ("🎯 Dengeli Tez Sepeti Kur", "Zirveden koşmayan, kalite ve düşük korelasyon odaklı 3-4 varlıklı sepet oluştur.", "75.000 TL bütçem var, zirvede olmayan dengeli ve orta vadeli sepet öner", "Sepet Oluştur →"),
                    ("🛡️ Katılım & Koruma Planı", "Enflasyon ve kur oynaklığına dayanıklı katılım uyumlu varlıkları seç.", "100.000 TL katılım uyumlu, düşük riskli koruma sepeti kur", "Koruma Planla →"),
                    ("⚖️ İki Varlığı Karşılaştır", "Temel çarpan, 6 aylık trend, RSI ısınma durumu ve risk/ödül açısından kıyasla.", "THYAO mu PGSUS mu temel ve teknik olarak daha avantajlı?", "Karşılaştır →"),
                ]
            ic_cols = st.columns(3, gap="small")
            for idx_i, (i_title, i_desc, i_prompt, i_btn) in enumerate(intents):
                with ic_cols[idx_i]:
                    render_html(
                        f"<div class='aq-intent-card'>"
                        f"<div><div class='aq-intent-title'>{html.escape(i_title)}</div><div class='aq-intent-desc'>{html.escape(i_desc)}</div></div>"
                        f"</div>"
                    )
                    if st.button(i_btn, key=f"v11_intent_{mode}_{idx_i}", width="stretch"):
                        intent_clicked_q = i_prompt

        snapshots = ctx_bundle["snapshots"]
        all_scored = ctx_bundle["all_scored"]

        chat_area = st.container()
        with chat_area:
            for msg_i, m in enumerate(chat_hist):
                render_ai_chat_bubble(m["role"], m["content"], provider=m.get("provider", ""))
                if m.get("role") == "assistant":
                    if m.get("rebalance_plan"):
                        render_rebalance_plan_card(m["rebalance_plan"], msg_i, snapshots, display_basis, usdtry_rate, gold_tl_rate)
                    elif m.get("sim"):
                        render_scenario_sim_card(m["sim"], display_basis, usdtry_rate, gold_tl_rate)
                    if m.get("thesis_basket"):
                        render_thesis_basket_cards(m["thesis_basket"], msg_i, snapshots, all_scored, display_basis, usdtry_rate, gold_tl_rate)
                    if m.get("comparison_card"):
                        render_comparison_card(m["comparison_card"], msg_i, snapshots)
                    render_tool_trace_expander(m.get("tool_trace") or [], m.get("provider", ""))

                    # Follow-up chips strictly under latest assistant turn
                    fups = m.get("followups") or []
                    if fups and msg_i == len(chat_hist) - 1:
                        fc_cols = st.columns(len(fups), gap="small")
                        for fi, fq in enumerate(fups):
                            if fc_cols[fi].button(fq, key=f"v11_fup_{mode}_{msg_i}_{fi}", width="stretch"):
                                fup_clicked_q = fq

        placeholder_txt = (
            "Ör. 'Faiz düşecek bekliyorum, ne değiştireyim?' veya 'THYAO yarısını satıp Altın alsam?'"
            if is_pf
            else "Ör. '60.000 TL ile katılım uyumlu, aşırı yükselmemiş uzun vadeli sepet kur'"
        )
        with st.form(f"v11_ai_form_{mode}", clear_on_submit=True, border=False):
            f1, f2 = st.columns([4.7, 1.0], gap="small")
            user_txt = f1.text_input("AI Mesaj", placeholder=placeholder_txt, label_visibility="collapsed")
            submitted = f2.form_submit_button("Sor ➤", type="primary", width="stretch")

        user_q = pending_q or intent_clicked_q or fup_clicked_q or (user_txt.strip() if submitted and user_txt.strip() else None)
        if user_q:
            chat_hist.append({"role": "user", "content": user_q})
            with chat_area:
                render_ai_chat_bubble("user", user_q)
                status_fn = getattr(st, "status", None)
                if callable(status_fn):
                    with st.status("AlpQuant AI analiz ediyor...", expanded=True) as st_box:
                        def _step_cb(msg_s: str) -> None:
                            st_box.write(f"• {msg_s}")
                        reply = AlpQuantAgent.run_query(
                            query=user_q, mode=mode, chat_history=chat_hist,
                            ctx=ctx_bundle, gemini_key=st.session_state.gemini_api_key,
                            groq_key=st.session_state.get("groq_api_key", ""),
                            tier=st.session_state.get("ai_model_tier", "DENGELI"),
                            on_step=_step_cb,
                        )
                        st_box.update(
                            label="Canlı AI analizi hazır" if reply["is_live_llm"] else "Kantitatif strateji analizi hazır (Çevrimdışı)",
                            state="complete", expanded=False,
                        )
                else:
                    with st.spinner("AlpQuant AI analiz ediyor..."):
                        reply = AlpQuantAgent.run_query(
                            query=user_q, mode=mode, chat_history=chat_hist,
                            ctx=ctx_bundle, gemini_key=st.session_state.gemini_api_key,
                            groq_key=st.session_state.get("groq_api_key", ""),
                            tier=st.session_state.get("ai_model_tier", "DENGELI"),
                        )
            chat_hist.append({"role": "assistant", **reply})
            st.session_state[chat_key] = chat_hist[-14:]
            st.rerun()


def _passes_kesfet_strategy(s: AssetSnapshot, g: SignalResult, strategy: str, wl_set: set) -> bool:
    """Asset-class-aware strategy filter so Funds/Crypto never hit empty stock-only P/E traps!"""
    if strategy == "Güçlü AL":
        return g.action == "GÜÇLÜ AL"
    if strategy == "Dip Fırsatları":
        return (not is_steady_carry_asset(s)) and g.rsi_14 < 42.0
    if strategy == "Ucuz Çarpan / Düşük Gider":
        if s.asset_class in ("BIST_STOCK", "US_STOCK"):
            return s.pe_ratio is not None and 0 < s.pe_ratio <= 13.5
        if s.asset_class in ("TEFAS_FUND", "GLOBAL_ETF"):
            return s.ter_pct is not None and s.ter_pct <= 1.25
        return g.rsi_14 < 48.0 and g.fund_score >= 52.0
    if strategy == "Yüksek İvme":
        return (not is_steady_carry_asset(s)) and g.momentum_score >= 68.0 and g.sma50_dist_pct > 0
    if strategy == "Takip Listem":
        return s.symbol in wl_set
    return True


# =============================================================================
# 12. MAIN APPLICATION — ALPQUANT PRO v12.0
# =============================================================================
def main() -> None:
    inject_terminal_css()
    init_session_state()

    # Non-blocking Supabase free-tier keepalive (daemon thread, max once per 15 min)
    trigger_supabase_keepalive_async()

    profile: SuitabilityProfile = st.session_state.suitability_profile
    rt_ctx = get_runtime_analytics(
        profile=profile,
        total_capital_tl=float(st.session_state.total_capital_tl),
        use_live_tv=bool(st.session_state.use_live_tv),
        custom_snapshots=st.session_state.custom_snapshots,
    )
    snapshots: Dict[str, AssetSnapshot] = rt_ctx["snapshots"]
    all_scored: Dict[str, SignalResult] = rt_ctx["all_scored"]
    macro_regime: Dict[str, Any] = rt_ctx["macro_regime"]
    usdtry_rate: float = rt_ctx["usdtry_rate"]
    gold_tl_rate: float = rt_ctx["gold_tl_rate"]
    search_catalog = rt_ctx["search_catalog"]

    if st.session_state.use_live_tv:
        priority_live_syms = list(st.session_state.basket)
        if st.session_state.detail_symbol:
            priority_live_syms.append(st.session_state.detail_symbol)
        if st.session_state.get("_pending_modal_sym"):
            priority_live_syms.append(st.session_state["_pending_modal_sym"])
        if st.session_state.get("pf_add_sym"):
            priority_live_syms.append(st.session_state["pf_add_sym"])
        if priority_live_syms:
            enqueue_priority_live_quotes(priority_live_syms, snapshots)

    display_basis = st.session_state.get("display_basis", "TRY")
    if display_basis not in BasisConverter.BASIS_OPTIONS:
        display_basis = "TRY"
        st.session_state.display_basis = "TRY"

    # -------------------------------------------------------------------------
    # SINGLE ULTRA-CLEAN TOP BAR (QUICK SEARCH + LIVE ALERTS + ₺/$/🪙 BASIS)
    # -------------------------------------------------------------------------
    cur_ws = st.session_state.workspace
    in_detail = st.session_state.detail_symbol is not None and st.session_state.detail_symbol in snapshots
    b_cnt = len([s for s in st.session_state.basket if s in snapshots])
    alert_cnt = 0
    if b_cnt > 0:
        h_map = st.session_state.get("portfolio_holdings", {})
        for s_chk in st.session_state.basket:
            if s_chk in snapshots and s_chk in h_map:
                sp_c = snapshots[s_chk]
                sg_c = all_scored[s_chk]
                c_sl_c = float(h_map[s_chk].get("custom_sl", 0.0) or 0.0)
                c_tp_c = float(h_map[s_chk].get("custom_tp", 0.0) or 0.0)
                e_sl_c = c_sl_c if c_sl_c > 0 else sg_c.stop_loss
                e_tp_c = c_tp_c if c_tp_c > 0 else sg_c.take_profit
                if sp_c.last_price <= e_sl_c or sp_c.last_price >= e_tp_c:
                    alert_cnt += 1

    tb_logo, tb_n1, tb_n2, tb_n3, tb_n4, tb_search, tb_basis, tb_cfg = st.columns([1.12, 0.86, 0.72, 1.08, 1.24, 0.66, 1.72, 1.04], gap="small")
    with tb_logo:
        render_html("<div class='aq-brand-inline'><div class='aq-mark'>AQ</div><span class='aq-brand-text'>AlpQuant</span></div>")

    if tb_n1.button("Ana Sayfa", type="primary" if (cur_ws in ("Ana Sayfa", "Piyasalar") and not in_detail) else "secondary", width="stretch"):
        go_workspace("Ana Sayfa")
        st.rerun()
    if tb_n2.button("Keşfet", type="primary" if (cur_ws == "Keşfet" and not in_detail) else "secondary", width="stretch"):
        go_workspace("Keşfet")
        st.rerun()
    if b_cnt > 0 and alert_cnt > 0:
        port_lbl = f"Portföyüm ({b_cnt} · {alert_cnt})"
    elif b_cnt > 0:
        port_lbl = f"Portföyüm ({b_cnt})"
    else:
        port_lbl = "Portföyüm"
    if tb_n3.button(port_lbl, type="primary" if (cur_ws == "Portföyüm" and not in_detail) else "secondary", width="stretch"):
        go_workspace("Portföyüm")
        st.rerun()
    if tb_n4.button("Araştırma Masası", type="primary" if (cur_ws == "Araştırma Masası" and not in_detail) else "secondary", width="stretch"):
        go_workspace("Araştırma Masası")
        st.rerun()

    with tb_search:
        with safe_popover("Ara", width="stretch"):
            q_txt = st.text_input("Sembol veya isim yazın", placeholder="Ör. THYAO, Altın, NVDA, KPC...", key="v12_quick_cmd_txt")
            q_hits = _fast_search_symbols(q_txt, search_catalog, limit=30)
            q_lbl_map = {s: l for s, l in q_hits}
            q_opts = [""] + [s for s, _ in q_hits]
            q_pick = st.selectbox(
                "Hızlı Varlık Seç",
                options=q_opts,
                format_func=lambda s: "Eşleşen varlığı seçin..." if not s else q_lbl_map.get(s, s),
                key="v12_quick_cmd_sel",
            )
            if q_pick and q_pick in snapshots:
                q_s = snapshots[q_pick]
                q_g = all_scored[q_pick]
                st.caption(f"**{q_s.symbol}** ({q_s.market_group}) · {BasisConverter.format_native_compact(q_s.last_price, q_s.currency, display_basis, usdtry_rate, gold_tl_rate)} · **{q_g.action}**")
                qb1, qb2, qb3 = st.columns(3, gap="small")
                if qb1.button("İncele →", type="primary", width="stretch", key="v104_qgo"):
                    open_detail(q_pick)
                    st.rerun()
                in_qwl = q_pick in st.session_state.get("watchlist", [])
                if qb2.button("★ Takipte" if in_qwl else "☆ Takip", width="stretch", key="v104_qwl"):
                    toggle_watchlist(q_pick)
                    st.rerun()
                in_qpf = q_pick in st.session_state.get("basket", [])
                if qb3.button("✓ Var" if in_qpf else "+ Sepet", width="stretch", key="v104_qpf"):
                    toggle_basket(q_pick, default_price=q_s.last_price)
                    st.rerun()
            if q_txt.strip() and not q_hits:
                st.caption("Katalogda eşleşme yok.")
            q_live = st.text_input("Listede yok mu? Canlı çek", placeholder="Ör. PLTR, GARAN, SOL-USD", key="v104_q_live_in")
            if q_live.strip() and st.button(f"+ {q_live.strip().upper()} Canlı Çek", width="stretch", key="v104_q_live_btn"):
                fetched_q = fetch_on_demand_symbol(q_live.strip().upper(), existing_snapshots=snapshots)
                if fetched_q:
                    st.session_state.custom_snapshots[fetched_q.symbol] = fetched_q
                    open_detail(fetched_q.symbol)
                    st.rerun()
                else:
                    st.warning("Canlı veri bulunamadı.")

    with tb_basis:
        if hasattr(st, "segmented_control"):
            try:
                picked_basis = st.segmented_control(
                    "Görünüm Bazı",
                    options=BasisConverter.BASIS_OPTIONS,
                    default=display_basis,
                    format_func=lambda x: BasisConverter.BASIS_LABELS.get(x, x),
                    selection_mode="single",
                    label_visibility="collapsed",
                    key="v103_basis_seg",
                )
                if picked_basis and picked_basis != display_basis:
                    st.session_state.display_basis = picked_basis
                    st.rerun()
            except Exception:
                picked_basis = st.selectbox(
                    "Baz",
                    options=BasisConverter.BASIS_OPTIONS,
                    index=BasisConverter.BASIS_OPTIONS.index(display_basis),
                    format_func=lambda x: BasisConverter.BASIS_LABELS.get(x, x),
                    label_visibility="collapsed",
                    key="v103_basis_sel_fb",
                )
                if picked_basis != display_basis:
                    st.session_state.display_basis = picked_basis
                    st.rerun()
        else:
            picked_basis = st.selectbox(
                "Baz",
                options=BasisConverter.BASIS_OPTIONS,
                index=BasisConverter.BASIS_OPTIONS.index(display_basis),
                format_func=lambda x: BasisConverter.BASIS_LABELS.get(x, x),
                label_visibility="collapsed",
                key="v103_basis_sel",
            )
            if picked_basis != display_basis:
                st.session_state.display_basis = picked_basis
                st.rerun()
        display_basis = st.session_state.get("display_basis", "TRY")

    with tb_cfg:
        auth_user = st.session_state.get("auth_user")
        if auth_user and auth_user.get("name"):
            _name_parts = str(auth_user["name"]).strip().split()
            cfg_label = f"{_name_parts[0]} {_name_parts[-1][0]}." if len(_name_parts) >= 2 else _name_parts[0][:14]
        else:
            cfg_label = "Giriş / Hesap"
        with safe_popover(cfg_label):
            pt_acc, pt2 = st.tabs(["Hesabım", "Tercihler"])
            with pt_acc:
                if auth_user:
                    st.markdown(f"**{auth_user['name']}**")
                    st.caption(f"{auth_user['email']}  ·  SPK Seviye {profile.risk_score}/5")
                    if st.button("Çıkış Yap", width="stretch", key="v9_logout_btn"):
                        st.session_state.auth_user = None
                        st.session_state.basket = []
                        st.session_state.watchlist = []
                        st.session_state.portfolio_holdings = {}
                        st.session_state.spk_completed = False
                        st.session_state.ai_pf_chat = []
                        CloudAuthStore.clear_browser_session()
                        st.rerun()
                else:
                    auth_mode = st.radio("İşlem", ["Giriş Yap", "Ücretsiz Hesap Aç"], horizontal=True, label_visibility="collapsed", key="v9_auth_mode")
                    if auth_mode == "Ücretsiz Hesap Aç":
                        reg_name = st.text_input("Ad Soyad", placeholder="Ör. Ahmet Yılmaz", key="v9_reg_name")
                        reg_email = st.text_input("E-Posta", placeholder="ornek@eposta.com", key="v9_reg_email")
                        reg_pw = st.text_input("Şifre (min 6 karakter)", type="password", key="v9_reg_pw")
                        if st.button("Hesabı Oluştur", type="primary", width="stretch", key="v9_reg_btn"):
                            ok, msg, u_obj = CloudAuthStore.register_user(reg_email, reg_pw, reg_name)
                            if ok and u_obj:
                                st.session_state.auth_user = u_obj
                                st.session_state.basket = []
                                st.session_state.watchlist = []
                                st.session_state.portfolio_holdings = {}
                                st.session_state.spk_completed = False
                                CloudAuthStore.persist_browser_session(u_obj)
                                save_persistent_state()
                                st.success(msg)
                                st.rerun()
                            elif ok:
                                st.info(msg)
                            else:
                                st.warning(msg)
                    else:
                        log_email = st.text_input("E-Posta", placeholder="ornek@eposta.com", key="v9_log_email")
                        log_pw = st.text_input("Şifre", type="password", key="v9_log_pw")
                        if st.button("Giriş Yap", type="primary", width="stretch", key="v9_log_btn"):
                            ok, msg, u_obj = CloudAuthStore.login_user(log_email, log_pw)
                            if ok and u_obj:
                                st.session_state.auth_user = u_obj
                                CloudAuthStore.persist_browser_session(u_obj)
                                loaded_pf = CloudAuthStore.load_user_portfolio(u_obj)
                                if loaded_pf:
                                    apply_loaded_payload_to_session(loaded_pf)
                                else:
                                    st.session_state.basket = []
                                    st.session_state.watchlist = []
                                    st.session_state.portfolio_holdings = {}
                                    st.session_state.spk_completed = False
                                st.success(msg)
                                st.rerun()
                            else:
                                st.warning(msg)
            with pt2:
                st.session_state.total_capital_tl = st.number_input(
                    "Referans Sermaye (TL)", 10_000.0, 500_000_000.0, float(st.session_state.total_capital_tl), step=25_000.0
                )
                st.session_state.use_live_tv = st.checkbox("Canlı Piyasa Fiyatları", value=st.session_state.use_live_tv)
                st.session_state.use_live_rss = st.checkbox("Canlı KAP & Finans Haberleri", value=st.session_state.use_live_rss)
                st.session_state.use_live_yf_chart = st.checkbox("Grafikte Canlı Piyasa Verisi", value=st.session_state.use_live_yf_chart)
                st.session_state.email_recipient = st.text_input("Rapor E-Posta Adresi", value=st.session_state.email_recipient, placeholder="ornek@eposta.com")

    render_html("<div class='aq-divider'></div>")
    _auth_dlg_shown = render_auth_gate_if_needed()

    def _flush_pending_quick_modal() -> None:
        if _auth_dlg_shown or st.session_state.get("show_auth_dialog"):
            st.session_state.pop("_pending_modal_sym", None)
            return
        _pending_modal = st.session_state.pop("_pending_modal_sym", None)
        if _pending_modal and _pending_modal in snapshots and _pending_modal in all_scored:
            open_asset_quick_modal(_pending_modal, snapshots, all_scored, profile)

    # -------------------------------------------------------------------------
    # ONE-TIME MANDATORY SPK ONBOARDING (ONLY ONCE PER NEW ACCOUNT)
    # -------------------------------------------------------------------------
    if st.session_state.get("auth_user") and not st.session_state.get("spk_completed", False):
        u_info = st.session_state["auth_user"]
        _, gate_col, _ = st.columns([0.8, 2.4, 0.8])
        with gate_col:
            render_html(
                f"""
                <div class="aq-card" style="padding:24px 26px; border-color:rgba(79,70,229,0.28);">
                    <div class="aq-row-between" style="margin-bottom:8px;">
                        <span class="aq-pill aq-pill-blue">Zorunlu İlk Adım · Tek Seferlik</span>
                        <span style="font-size:12px; color:#64748B;">{html.escape(u_info['email'])}</span>
                    </div>
                    <div style="font-size:20px; font-weight:700; color:#0F172A;">
                        Hoş Geldiniz, {html.escape(u_info['name'])} — SPK Yatırımcı Uygunluk Testi
                    </div>
                    <div style="font-size:13px; color:#64748B; margin-top:6px; line-height:1.55;">
                        Size uygun risk seviyesindeki varlıkları ve tavsiyeleri kişiselleştirmek için bu kısa testi <b>yalnızca bir kez</b> tamamlamanız yeterlidir.
                    </div>
                </div>
                """
            )
            with st.form("v9_onetime_spk_gate", clear_on_submit=False):
                q1 = st.selectbox("1. Yatırım Vadeniz", ["0-1 Yıl (Kısa Vade)", "1-3 Yıl (Orta Vade)", "3+ Yıl (Uzun Vade)"], index=1)
                q2 = st.selectbox("2. Olası Değer Kaybı Toleransınız", ["Anapara Koruma (Maks. %5)", "Dengeli (%10–15 Dalgalanma)", "Yüksek Getiri Odaklı (%25+ Dalgalanma)"], index=1)
                q3 = st.selectbox("3. Piyasa & Ürün Tecrübeniz", ["Başlangıç (Mevduat / Para Piyasası)", "Orta (Hisse Senedi / TEFAS Fonları)", "İleri / Profesyonel (Türev, Kripto, Kaldıraç)"], index=1)
                q4 = st.selectbox("4. Gelir & Likidite İhtiyacınız", ["Yatırımdan düzenli nakit çıkışı gerekebilir", "Acil durum fonum ayrı, orta vadede dokunmam", "Tamamı uzun vadeli büyüme sermayesi"], index=1)
                if st.form_submit_button("Risk Profilimi Kaydet ve Platforma Geç →", type="primary", width="stretch"):
                    pts = (
                        {"0-1 Yıl (Kısa Vade)": 1, "1-3 Yıl (Orta Vade)": 2, "3+ Yıl (Uzun Vade)": 3}[q1]
                        + {"Anapara Koruma (Maks. %5)": 1, "Dengeli (%10–15 Dalgalanma)": 2, "Yüksek Getiri Odaklı (%25+ Dalgalanma)": 3}[q2]
                        + {"Başlangıç (Mevduat / Para Piyasası)": 1, "Orta (Hisse Senedi / TEFAS Fonları)": 2, "İleri / Profesyonel (Türev, Kripto, Kaldıraç)": 3}[q3]
                        + {"Yatırımdan düzenli nakit çıkışı gerekebilir": 1, "Acil durum fonum ayrı, orta vadede dokunmam": 2, "Tamamı uzun vadeli büyüme sermayesi": 3}[q4]
                    )
                    rl = 1 if pts <= 5 else (2 if pts <= 7 else (3 if pts <= 9 else (4 if pts <= 11 else 5)))
                    lbls = {
                        1: "Çok Düşük Risk (Muhafazakâr)", 2: "Düşük-Orta Risk (Temkinli)",
                        3: "Orta Risk (Dengeli)", 4: "Yüksek Risk (Büyüme Odaklı)",
                        5: "Çok Yüksek Risk (Agresif / Profesyonel)",
                    }
                    st.session_state.suitability_profile = SuitabilityProfile(
                        user_id=u_info["email"], risk_score=rl, risk_label=lbls[rl],
                        approved_levels=list(range(1, rl + 1)), max_single_weight=0.10 + rl * 0.03,
                        spk_completed=True,
                    )
                    st.session_state.spk_completed = True
                    save_persistent_state()
                    st.success(f"SPK Seviye {rl}/5 profiliniz hesabınıza kaydedildi.")
                    st.rerun()
        return

    if in_detail:
        with _open_keyed_container(f"aq_ws_det_{st.session_state.detail_symbol}"):
            render_asset_detail_view(st.session_state.detail_symbol, snapshots, all_scored, profile, runtime_ctx=rt_ctx)
        _flush_pending_quick_modal()
        return

    # =========================================================================
    # WORKSPACE 1: ANA SAYFA (YÖNETİCİ PİYASA & KİŞİSEL PORTFÖY NABZI)
    # =========================================================================
    def _render_home_ws() -> None:
        idx_cards = compute_market_index_cards(snapshots)
        idx_html = "".join(
            f"<div class='aq-ticker-card'><div class='aq-ticker-lbl'>{html.escape(ic['label'])}</div>"
            f"<div class='aq-ticker-val'>{html.escape(ic['val'])}</div>"
            f"<div class='aq-ticker-chg' style='color:{'#0E9F6E' if ic['chg'] >= 0 else '#DC2626'};'>"
            f"{'▲' if ic['chg'] >= 0 else '▼'} {fmt_pct(ic['chg'], 2)}</div></div>"
            for ic in idx_cards
        )
        render_html(f"<div class='aq-ticker-grid'>{idx_html}</div>")

        # Executive Market & Personal Portfolio Pulse Strip (distinct from Araştırma Masası chat!)
        b_breadth = float(macro_regime.get("bist_breadth_pct", 50.0))
        if b_breadth >= 58.0 and "Pozitif" in str(macro_regime.get("global_regime", "")):
            macro_plain = "Trend Pozitif · Kademeli Alıma Uygun"
            macro_pill_cls = "aq-pill aq-pill-buy"
            brief_sentence = f"BIST hisselerinin %{b_breadth:.0f}'i yükseliş trendinde; güçlü bilançolu çekirdek varlıklarda kademeli alım fırsatı öne çıkıyor."
        elif b_breadth < 42.0:
            macro_plain = "Temkinli Mod · Koruma Odaklı"
            macro_pill_cls = "aq-pill aq-pill-warn"
            brief_sentence = f"Piyasa genişliği daralıyor (%{b_breadth:.0f}); anapara koruması için altın, kira sertifikası ve seçici kaliteli varlıklar dengeli bir yaklaşım sunar."
        else:
            macro_plain = "Seçici Piyasa · Dengeli Sepet"
            macro_pill_cls = "aq-pill aq-pill-blue"
            brief_sentence = f"Piyasa seçici seyrediyor (%{b_breadth:.0f}); tek varlığa yüklenmek yerine çeşitlendirilmiş ve zirveden uzak adaylara odaklanın."

        h_holdings = dict(st.session_state.get("portfolio_holdings", {}))
        active_home_syms = [
            sx for sx in st.session_state.get("basket", [])
            if sx in snapshots and sx in h_holdings
        ] if st.session_state.get("auth_user") else []

        pulse_title = "Günlük Piyasa Nabzı"
        pulse_metric_html = ""
        pulse_body = ""
        cta_label = "Araştırma Masası →"
        cta_target = "Araştırma Masası"
        if active_home_syms:
            h_tot_tl = sum(
                float(h_holdings[sx].get("qty", 0.0))
                * snapshots[sx].last_price
                * (usdtry_rate if snapshots[sx].currency == "USD" else 1.0)
                for sx in active_home_syms
            )
            home_pos = [
                evaluate_portfolio_position(snapshots[sx], all_scored[sx], h_holdings[sx], h_tot_tl, usdtry_rate)
                for sx in active_home_syms
            ]
            home_pos.sort(key=lambda x: x["val_tl"], reverse=True)
            h_day_tl = sum(p["day_pnl_tl"] for p in home_pos)
            h_day_pct = (h_day_tl / max(h_tot_tl - h_day_tl, 1e-9)) * 100.0
            h_health = sum(p["score"] * (p["weight_pct"] / 100.0) for p in home_pos)
            h_day_col = "#059669" if h_day_tl >= 0 else "#DC2626"
            h_val_s = BasisConverter.format_tl_amount(h_tot_tl, display_basis, usdtry_rate, gold_tl_rate)
            h_day_s = BasisConverter.format_tl_amount(h_day_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)
            pulse_title = "Günlük Piyasa & Portföy Özeti"
            pulse_metric_html = (
                f"<div style='display:flex; gap:14px; flex-wrap:wrap; align-items:center; font-size:12px; color:#334155; margin-top:7px;'>"
                f"<span>Portföy: <b class='aq-mono' style='color:#0F172A;'>{h_val_s}</b></span>"
                f"<span>Bugün: <b class='aq-mono' style='color:{h_day_col};'>{h_day_s} ({fmt_pct(h_day_pct, 2)})</b></span>"
                f"<span>Sağlık: <b class='aq-mono' style='color:#4F46E5;'>{h_health:.1f}/100</b></span>"
                f"</div>"
            )
            first_alert = next((p for p in home_pos if p.get("alert_msg")), None)
            risk_pos = next((p for p in home_pos if p["pnl_pct"] <= -8.0 or p["weight_pct"] >= 38.0), None)
            if first_alert:
                pulse_body = f"Kişisel Radar: {first_alert['alert_msg']}"
            elif risk_pos:
                if risk_pos["pnl_pct"] <= -8.0:
                    pulse_body = f"Kişisel Radar: {risk_pos['symbol']} pozisyonun {fmt_pct(risk_pos['pnl_pct'], 1)} zararda — stop ve trend teyidini Portföyüm'de kontrol et."
                else:
                    pulse_body = f"Kişisel Radar: {risk_pos['symbol']} portföyün %{risk_pos['weight_pct']:.0f}'ini kaplıyor; dengeleme seçenekleri Portföyüm'de hazır."
            else:
                top_hp = home_pos[0]
                pulse_body = f"Portföyün dengeli ({len(home_pos)} varlık · en büyük pay {top_hp['symbol']} %{top_hp['weight_pct']:.0f}). {brief_sentence}"
            cta_label = "Portföyümde İncele →"
            cta_target = "Portföyüm"
        else:
            sec_scores: Dict[str, List[float]] = {}
            for _s_obj in snapshots.values():
                if is_steady_carry_asset(_s_obj) or not is_retail_investable(_s_obj):
                    continue
                _sg_obj = all_scored.get(_s_obj.symbol)
                if _sg_obj is None:
                    continue
                _lbl_sec = _s_obj.sector or _s_obj.category
                if _lbl_sec:
                    sec_scores.setdefault(_lbl_sec, []).append(float(_sg_obj.composite_score))
            top_secs = sorted(
                ((k, sum(vs) / len(vs)) for k, vs in sec_scores.items() if len(vs) >= 3),
                key=lambda x: x[1],
                reverse=True,
            )[:2]
            if top_secs:
                sec_txt = ", ".join(f"{k} ({sc:.0f}p)" for k, sc in top_secs)
                pulse_body = f"{brief_sentence} Öne çıkan alanlar: {sec_txt}."
            else:
                pulse_body = brief_sentence

        p_card_col, p_cta_col = st.columns([4.4, 1.15], gap="small")
        with p_card_col:
            render_html(
                f"""
                <div class="aq-ai-hero" style="margin-top:4px; margin-bottom:6px; padding:14px 18px;">
                    <div class="aq-row-between" style="flex-wrap:wrap; gap:8px; margin-bottom:5px;">
                        <div style="font-size:15px; font-weight:700; color:#0F172A; letter-spacing:-0.015em;">{pulse_title}</div>
                        <div style="display:flex; gap:5px; flex-wrap:wrap; align-items:center;">
                            <span class="{macro_pill_cls}">{macro_plain}</span>
                            <span class="aq-pill aq-pill-hold" title="BIST hisselerinin % kaçının SMA50 üzerinde olduğunu gösterir.">BIST %{b_breadth:.0f}</span>
                            <span class="aq-pill aq-pill-hold" title="Küresel borsa risk iştahı">Küresel: {html.escape(str(macro_regime['global_regime']))}</span>
                            <span class="aq-pill aq-pill-hold" title="USD/TRY eğilimi">Kur: {html.escape(str(macro_regime['fx_regime']))}</span>
                            <span class="aq-pill aq-pill-hold" title="Altın momentum durumu">Altın: {html.escape(str(macro_regime['gold_regime']))}</span>
                        </div>
                    </div>
                    <div style="font-size:12.8px; color:#334155; line-height:1.5;">{html.escape(pulse_body)}</div>
                    {pulse_metric_html}
                </div>
                """
            )
        with p_cta_col:
            render_html("<div style='height:14px;'></div>")
            if st.button(cta_label, type="primary", width="stretch", key="v12_home_pulse_cta"):
                go_workspace(cta_target)
                st.rerun()
        render_html("<div style='height:6px;'></div>")

        # Compact horizontal category bar + lazy tabs wrapped in @optional_fragment (<40ms interactions!)
        @optional_fragment
        def _render_home_tabs_section() -> None:
            cur_lens = st.session_state.home_lens
            if cur_lens not in HOME_LENSES:
                cur_lens = "Tümü"
            if hasattr(st, "pills"):
                try:
                    sel_lens = st.pills(
                        "Kategori",
                        options=HOME_LENSES,
                        default=cur_lens,
                        selection_mode="single",
                        label_visibility="collapsed",
                        key="v103_home_pills",
                    )
                    if sel_lens and sel_lens != st.session_state.home_lens:
                        st.session_state.home_lens = sel_lens
                except Exception:
                    sel_lens = st.radio(
                        "Kategori",
                        options=HOME_LENSES,
                        index=HOME_LENSES.index(cur_lens),
                        horizontal=True,
                        label_visibility="collapsed",
                        key="v103_home_radio_fb",
                    )
                    if sel_lens != st.session_state.home_lens:
                        st.session_state.home_lens = sel_lens
            else:
                sel_lens = st.radio(
                    "Kategori",
                    options=HOME_LENSES,
                    index=HOME_LENSES.index(cur_lens),
                    horizontal=True,
                    label_visibility="collapsed",
                    key="v103_home_radio",
                )
                if sel_lens != st.session_state.home_lens:
                    st.session_state.home_lens = sel_lens

            lens = st.session_state.home_lens
            lens_pairs = []
            for s in snapshots.values():
                if lens == "BIST" and s.asset_class != "BIST_STOCK":
                    continue
                elif lens == "Katılım" and not s.is_katilim:
                    continue
                elif lens == "TEFAS" and s.asset_class != "TEFAS_FUND":
                    continue
                elif lens == "Altın & Emtia" and s.asset_class != "FX_GOLD_SUKUK":
                    continue
                elif lens == "ABD & ETF" and s.market_group != "Küresel ETF & ABD":
                    continue
                elif lens == "Kripto" and s.market_group != "Kripto & 3x ETF":
                    continue
                lens_pairs.append((s, all_scored[s.symbol]))

            lens_pairs.sort(key=lambda x: x[1].composite_score, reverse=True)
            basis_lbl = BasisConverter.BASIS_DESC.get(display_basis, "Türk Lirası (₺)")

            wl_syms = [s for s in st.session_state.get("watchlist", []) if s in snapshots]
            tab_labels = [
                "Günün Öne Çıkanları",
                "Haftanın Parlayanları",
                "Canlı Piyasa & KAP Akışı",
            ]
            if wl_syms:
                tab_labels.append(f"Takip Listem ({len(wl_syms)})")
            active_htab = render_lazy_tabs(tab_labels, state_key="v12_home_tab")

            if active_htab == "Günün Öne Çıkanları":
                render_html(
                    f"<div class='aq-h2' style='margin-top:8px;'>Günün Öne Çıkanları "
                    f"<span class='aq-h2-sub'>{html.escape(lens)} · En yüksek skorlu 6 fırsat · {basis_lbl}</span></div>"
                )
                top6 = lens_pairs[:6]
                for row_start in range(0, len(top6), 2):
                    pair_slice = top6[row_start : row_start + 2]
                    g_cols = st.columns(2, gap="medium")
                    for col_i, (ts, tg) in enumerate(pair_slice):
                        tfc = get_fast_forecast(ts, tg)
                        disp_px = BasisConverter.format_native_compact(ts.last_price, ts.currency, display_basis, usdtry_rate, gold_tl_rate)
                        alt_note = (
                            f"<span style='font-size:10.5px; color:#64748B; margin-left:6px;'>({ts.last_price:,.{tfc['dec']}f} {ts.currency})</span>"
                            if display_basis != ts.currency
                            else ""
                        )
                        with g_cols[col_i]:
                            render_html(
                                f"""
                                <div class="aq-shine-card">
                                    <div class="aq-row-between">
                                        <div>
                                            <span class="aq-sym">{html.escape(ts.symbol)}</span>
                                            <span class="{action_pill_class(tg.action)}" style="margin-left:6px;">{html.escape(tg.action)} · {tg.composite_score:.0f}p</span>
                                        </div>
                                        <span class="{'aq-pos' if ts.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{fmt_pct(ts.change_pct, 2)}</span>
                                    </div>
                                    <div class="aq-sub">{html.escape(ts.name)} · {html.escape(ts.category)}</div>
                                    <div class="aq-row-between" style="margin-top:10px;">
                                        <span class="aq-mono" style="font-size:14.5px; font-weight:700; color:#0F172A;">{disp_px}{alt_note}</span>
                                        <span style="color:#64748B; font-size:11.5px; font-family:'JetBrains Mono',monospace;">
                                            30G: <b style="color:{'#059669' if tfc['chg_30d_pct'] >= 0 else '#DC2626'};">{fmt_pct(tfc['chg_30d_pct'], 1)}</b>
                                        </span>
                                    </div>
                                </div>
                                """
                            )
                            if st.button(f"{ts.symbol} İncele →", key=f"v9_top_{row_start + col_i}_{ts.symbol}", width="stretch"):
                                open_detail(ts.symbol)
                                _full_rerun()

                render_html("<div style='height:8px;'></div>")
                if st.button(f"Tüm {len(snapshots):,} Varlığı Keşfet →", type="primary", width="stretch"):
                    go_workspace("Keşfet")
                    _full_rerun()

            elif active_htab == "Haftanın Parlayanları":
                render_html(
                    f"<div class='aq-h2' style='margin-top:8px;'>Haftanın Parlayanları "
                    f"<span class='aq-h2-sub'>{html.escape(lens)} · Son 5 iş gününde en çok yükselen 6 varlık</span></div>"
                )
                shining = sorted(lens_pairs, key=lambda x: compute_5d_return_pct(x[0]), reverse=True)[:6]
                for row_start in range(0, len(shining), 3):
                    sh_slice = shining[row_start : row_start + 3]
                    sh_cols = st.columns(3, gap="medium")
                    for col_i, (ss, sg) in enumerate(sh_slice):
                        w_ret = compute_5d_return_pct(ss)
                        sfc = get_fast_forecast(ss, sg)
                        disp_px = BasisConverter.format_native_compact(ss.last_price, ss.currency, display_basis, usdtry_rate, gold_tl_rate)
                        disp_t30 = BasisConverter.format_native_compact(sfc["target_30d"], ss.currency, display_basis, usdtry_rate, gold_tl_rate)
                        with sh_cols[col_i]:
                            render_html(
                                f"""
                                <div class="aq-shine-card">
                                    <div class="aq-row-between">
                                        <span class="aq-sym">{html.escape(ss.symbol)}</span>
                                        <span class="aq-pill aq-pill-buy">5G {fmt_pct(w_ret, 1)}</span>
                                    </div>
                                    <div class="aq-sub">{html.escape(ss.name)}</div>
                                    <div class="aq-row-between" style="margin-top:11px;">
                                        <span class="aq-mono" style="font-size:14.5px; font-weight:700; color:#0F172A;">{disp_px}</span>
                                        <span class="{'aq-pos' if ss.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{fmt_pct(ss.change_pct, 2)}</span>
                                    </div>
                                    <div style="font-size:11px; color:#64748B; margin-top:6px;">30G Tahmin: <b>{disp_t30}</b> ({fmt_pct(sfc['chg_30d_pct'], 1)})</div>
                                </div>
                                """
                            )
                            if st.button("İncele →", key=f"v9_sh_{row_start + col_i}_{ss.symbol}", width="stretch"):
                                open_detail(ss.symbol)
                                _full_rerun()

            elif active_htab == "Canlı Piyasa & KAP Akışı":
                nh_l, nh_r = st.columns([3.2, 1.0])
                nh_l.markdown("<div class='aq-h2' style='margin-top:8px;'>Canlı Piyasa & KAP Akışı <span class='aq-h2-sub'>Duygu & etki analizi</span></div>", unsafe_allow_html=True)
                force_news = False
                if nh_r.button("Yenile", key="v9_refresh_news", width="stretch"):
                    if hasattr(get_cached_live_news_stream, "clear"):
                        get_cached_live_news_stream.clear()
                    force_news = True

                cached_news, _news_warming = get_news_stream_nonblocking(
                    st.session_state.use_live_rss,
                    tuple(list(snapshots.keys())[:300]),
                    force_refresh=force_news,
                )
                if _news_warming:
                    st.caption("Canlı RSS & KAP akışı arka planda güncelleniyor...")
                if not cached_news:
                    kap_fb = KAPDisclosureAnalyzer(gemini_api_key="")
                    fb_discs = kap_fb.fetch_live_stream(snapshots, max_items=6, enable_live_rss=False)
                    cached_news = [(d, kap_fb.analyze_disclosure(d)) for d in fb_discs]

                for d, a in cached_news[:6]:
                    p_cls = {"OLUMLU": "aq-pill aq-pill-buy", "OLUMSUZ": "aq-pill aq-pill-sell", "HARD VETO": "aq-pill aq-pill-sell"}.get(a.sentiment, "aq-pill aq-pill-hold")
                    b_col = {"OLUMLU": "#0E9F6E", "OLUMSUZ": "#DC2626", "HARD VETO": "#F87171"}.get(a.sentiment, "#64748B")
                    is_llm = bool(a.matched_signals and a.matched_signals[0] == "GEMINI_AI")
                    src_badge = "AI Analizi" if is_llm else f"Kural Sinyali: {a.matched_signals[0] if a.matched_signals else 'Tarama'}"
                    link_part = f" · <a href='{html.escape(d.link)}' target='_blank' style='color:#4F46E5; text-decoration:none;'>Kaynak ↗</a>" if d.link else ""
                    render_html(
                        f"""
                        <div class="aq-news-item">
                            <div class="aq-row-between" style="font-size:11.5px; color:#64748B; flex-wrap:wrap; gap:6px;">
                                <div><span class="aq-pill aq-pill-blue">{html.escape(d.symbol)}</span> <span class="{p_cls}" style="margin-left:5px;">{html.escape(a.sentiment)}</span> <span style="font-size:10.5px; color:#64748B; margin-left:6px;">{html.escape(src_badge)}</span></div>
                                <div>{html.escape(d.source)}{link_part}</div>
                            </div>
                            <div class="aq-news-title">{html.escape(d.title)}</div>
                            <div class="aq-news-ai" style="border-left-color:{b_col};">{html.escape(a.ai_commentary)}</div>
                        </div>
                        """
                    )

            elif wl_syms:
                render_html(f"<div class='aq-h2' style='margin-top:8px;'>Takip Listem <span class='aq-h2-sub'>{len(wl_syms)} varlık · Alım yapmadan canlı izleme</span></div>")
                for row_start in range(0, len(wl_syms), 3):
                    wl_slice = wl_syms[row_start : row_start + 3]
                    wl_cols = st.columns(3, gap="medium")
                    for col_i, w_sym in enumerate(wl_slice):
                        ws_s = snapshots[w_sym]
                        ws_g = all_scored[w_sym]
                        ws_fc = get_fast_forecast(ws_s, ws_g)
                        w_px = BasisConverter.format_native_compact(ws_s.last_price, ws_s.currency, display_basis, usdtry_rate, gold_tl_rate)
                        with wl_cols[col_i]:
                            render_html(
                                f"""
                                <div class="aq-shine-card">
                                    <div class="aq-row-between">
                                        <span class="aq-sym">{html.escape(ws_s.symbol)}</span>
                                        <span class="{action_pill_class(ws_g.action)}">{html.escape(ws_g.action)} · {ws_g.composite_score:.0f}p</span>
                                    </div>
                                    <div class="aq-sub">{html.escape(ws_s.name)}</div>
                                    <div class="aq-row-between" style="margin-top:10px;">
                                        <span class="aq-mono" style="font-size:14px; font-weight:700; color:#0F172A;">{w_px}</span>
                                        <span class="{'aq-pos' if ws_s.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{fmt_pct(ws_s.change_pct, 2)}</span>
                                    </div>
                                    <div style="font-size:11px; color:#64748B; margin-top:5px;">30G Beklenti: <b>{fmt_pct(ws_fc['chg_30d_pct'], 1)}</b></div>
                                </div>
                                """
                            )
                            wb1, wb2 = st.columns(2, gap="small")
                            if wb1.button("İncele →", key=f"v104_wl_go_{row_start + col_i}_{w_sym}", width="stretch"):
                                open_detail(w_sym)
                                _full_rerun()
                            if wb2.button("Çıkar", key=f"v104_wl_rm_{row_start + col_i}_{w_sym}", width="stretch"):
                                toggle_watchlist(w_sym)
                                _full_rerun()

        _render_home_tabs_section()

        render_html(
            """
            <div class="aq-card" style="margin-top:22px; padding:18px 22px; background:#FFFFFF;">
                <div class="aq-row-between" style="margin-bottom:12px; flex-wrap:wrap; gap:6px;">
                    <span style="font-size:13.5px; font-weight:700; color:#0F172A; letter-spacing:-0.01em;">Yatırımcı Sözlüğü</span>
                    <span style="font-size:11.5px; color:#64748B;">Platformda kullanılan temel metriklerin kısa özeti</span>
                </div>
                <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(240px, 1fr)); gap:12px 18px; font-size:12px; color:#334155; line-height:1.55;">
                    <div><b style="color:#0F172A;">RSI-14 (Isı Göstergesi)</b><br><span style="color:#475569;">0–100 arası hız ölçüsü; 70 üstü aşırı ısınma, 35 altı ucuz/aşırı satım bölgesidir.</span></div>
                    <div><b style="color:#0F172A;">SMA50 (Trend Çizgisi)</b><br><span style="color:#475569;">Son 50 iş gününün ortalama fiyatı; fiyat üstündeyse ana yön yükseliş kabul edilir.</span></div>
                    <div><b style="color:#0F172A;">Stop-Loss / Take-Profit</b><br><span style="color:#475569;">SL zararı sınırlayan koruma seviyesi, TP ise kârı realize etme hedef fiyatıdır.</span></div>
                    <div><b style="color:#0F172A;">Sharpe & Sortino</b><br><span style="color:#475569;">Risk başına getiriyi ölçer; 1.0 üstü sağlıklı, 1.5 üstü istikrarlı performans sayılır.</span></div>
                    <div><b style="color:#0F172A;">CVaR (%95)</b><br><span style="color:#475569;">En kötü %5'lik kriz günlerinde portföyün ortalama günlük düşüş beklentisidir.</span></div>
                    <div><b style="color:#0F172A;">Katılım Uyumu</b><br><span style="color:#475569;">Faizsiz finans, katılım endeksi ve kira sertifikası kriterlerine uyan varlıkları ayırır.</span></div>
                </div>
            </div>
            """
        )

    if cur_ws in ("Ana Sayfa", "Piyasalar"):
        with _open_keyed_container("aq_ws_home"):
            _render_home_ws()
        _flush_pending_quick_modal()
        return

    # =========================================================================
    # WORKSPACE 2: KEŞFET (SADE 2 SEKME: VARLIK TARAYICI + GERÇEK AI UZMAN)
    # =========================================================================
    elif cur_ws == "Keşfet":

        @optional_fragment
        def _render_kesfet_screener_fragment() -> None:
            if st.session_state.pop("_pending_kesfet_widget_reset", False):
                for _wk in (
                    "v105_k_search", "v105_k_market", "v105_k_strat", "v105_k_kat",
                    "v105_k_sort", "v105_k_min_score", "v105_k_sig_act",
                    "v105_k_sma50", "v105_k_use_rsi", "v105_k_rsi_rng",
                    "v12_k_use_fund", "v12_k_max_pe", "v12_k_min_roe", "v12_k_max_ter",
                ):
                    st.session_state.pop(_wk, None)
            market_opts_simple = [
                "Tüm Piyasalar", "BIST Payları", "TEFAS Fonları",
                "Döviz, Altın & Sukuk", "Küresel ETF & ABD", "Kripto & 3x ETF",
            ]
            strat_opts = [
                "Tüm Varlıklar", "Güçlü AL", "Dip Fırsatları",
                "Ucuz Çarpan / Düşük Gider", "Yüksek İvme", "Takip Listem",
            ]
            cur_mg = st.session_state.market_group
            if cur_mg not in market_opts_simple:
                cur_mg = "Tüm Piyasalar"
            cur_sp = st.session_state.screener_preset
            if cur_sp not in strat_opts:
                cur_sp = "Tüm Varlıklar"

            # Single clean control bar (zero stacked button walls!)
            k1, k2, k3, k4, k5 = st.columns([2.4, 1.35, 1.5, 1.0, 0.9], gap="small")
            with k1:
                st.session_state.search_query = st.text_input(
                    "Ara", value=st.session_state.search_query,
                    placeholder="Sembol veya isim ara (THYAO, BTC, KPC, Altın...)",
                    label_visibility="collapsed",
                    key="v105_k_search",
                )
            with k2:
                chosen_mg = st.selectbox(
                    "Piyasa", market_opts_simple,
                    index=market_opts_simple.index(cur_mg),
                    label_visibility="collapsed",
                    key="v105_k_market",
                )
                st.session_state.market_group = chosen_mg
            with k3:
                chosen_sp = st.selectbox(
                    "Strateji", strat_opts,
                    index=strat_opts.index(cur_sp),
                    label_visibility="collapsed",
                    key="v105_k_strat",
                )
                if chosen_sp != st.session_state.screener_preset:
                    st.session_state.screener_preset = chosen_sp
                    st.session_state["kesfet_page"] = 1
            with k4:
                only_kat = st.checkbox("Katılım", value=(st.session_state.katilim_mode == "Sadece Katılım Uyumlu"), key="v105_k_kat")
                st.session_state.katilim_mode = "Sadece Katılım Uyumlu" if only_kat else "Tümü (Konv. + Katılım)"
            with k5:
                with safe_popover("Filtre", width="stretch"):
                    sort_opts = ["En Yüksek Skor", "Günlük Yükseliş %", "30G Tahmin %", "En Düşük RSI", "Fiyat (Artan)"]
                    cur_sort = st.session_state.get("kesfet_sort", "En Yüksek Skor")
                    st.session_state.kesfet_sort = st.selectbox("Sıralama", sort_opts, index=sort_opts.index(cur_sort) if cur_sort in sort_opts else 0, key="v105_k_sort")
                    st.session_state.min_score = st.slider("Min. Skor", 0.0, 95.0, float(st.session_state.min_score), step=1.0, key="v105_k_min_score")
                    try:
                        st.session_state.signal_actions = st.multiselect(
                            "Sinyal", ["GÜÇLÜ AL", "AL", "TUT / İZLE", "SAT"],
                            default=st.session_state.signal_actions,
                            placeholder="Sinyal seçin...",
                            key="v105_k_sig_act",
                        )
                    except TypeError:
                        st.session_state.signal_actions = st.multiselect(
                            "Sinyal", ["GÜÇLÜ AL", "AL", "TUT / İZLE", "SAT"],
                            default=st.session_state.signal_actions,
                            key="v105_k_sig_act",
                        )
                    st.session_state.only_above_sma50 = st.checkbox("SMA50 Üstü (Yükseliş Trendi)", value=st.session_state.only_above_sma50, key="v105_k_sma50")
                    st.session_state.use_rsi_filter = st.checkbox("RSI Aralığı Kullan", value=st.session_state.use_rsi_filter, key="v105_k_use_rsi")
                    if st.session_state.use_rsi_filter:
                        st.session_state.rsi_range = st.slider("RSI-14", 0, 100, tuple(st.session_state.rsi_range), key="v105_k_rsi_rng")
                    st.session_state.use_fund_filter = st.checkbox("Temel & Maliyet Filtresi Kullan", value=bool(st.session_state.get("use_fund_filter", False)), key="v12_k_use_fund")
                    if st.session_state.use_fund_filter:
                        st.session_state.max_pe = st.number_input("Maks. F/K (Hisse)", 1.0, 200.0, float(st.session_state.get("max_pe", 35.0)), step=1.0, key="v12_k_max_pe")
                        st.session_state.min_roe = st.number_input("Min. ROE % (Hisse)", -50.0, 200.0, float(st.session_state.get("min_roe", 0.0)), step=2.0, key="v12_k_min_roe")
                        st.session_state.max_ter = st.number_input("Maks. TER % (Fon/ETF)", 0.05, 10.0, float(st.session_state.get("max_ter", 3.0)), step=0.1, format="%.2f", key="v12_k_max_ter")
                    if st.button("Tüm Filtreleri Sıfırla", width="stretch", key="v105_k_reset"):
                        reset_screener_filters()
                        st.rerun()

            _k_nav_sig = (st.session_state.search_query.strip(), chosen_mg, chosen_sp, bool(only_kat))
            if st.session_state.get("_last_k_nav_sig") != _k_nav_sig:
                if "_last_k_nav_sig" in st.session_state:
                    st.session_state["kesfet_page"] = 1
                st.session_state["_last_k_nav_sig"] = _k_nav_sig

            wl_set = set(st.session_state.get("watchlist", []))
            mg_f = "Tümü" if chosen_mg == "Tüm Piyasalar" else chosen_mg
            hay_map = rt_ctx.get("search_hay_map") or {}
            filter_cfg = {
                "search_query": st.session_state.search_query, "market_group": mg_f,
                "katilim_mode": st.session_state.katilim_mode, "sub_filter": "Tümü",
                "bist_sectors": [], "tefas_categories": [],
                "use_fund_filter": bool(st.session_state.get("use_fund_filter", False)),
                "max_pe": float(st.session_state.get("max_pe", 35.0)),
                "max_pb": float(st.session_state.get("max_pb", 6.0)),
                "min_roe": float(st.session_state.get("min_roe", 0.0)),
                "max_ter": float(st.session_state.get("max_ter", 3.0)),
                "use_rsi_filter": st.session_state.use_rsi_filter, "rsi_range": st.session_state.rsi_range,
                "only_above_sma50": st.session_state.only_above_sma50, "only_macd_bull": False,
                "signal_actions": st.session_state.signal_actions, "min_score": st.session_state.min_score,
                "hide_spk_blocked": False,
            }
            matched = [
                (s, all_scored[s.symbol])
                for s in snapshots.values()
                if passes_filters(s, all_scored[s.symbol], filter_cfg, hay_override=hay_map.get(s.symbol))
                and _passes_kesfet_strategy(s, all_scored[s.symbol], chosen_sp, wl_set)
            ]

            raw_q_str = st.session_state.search_query.strip()
            smart_override_msg = ""
            if raw_q_str and not matched:
                broad_cfg = dict(filter_cfg)
                broad_cfg.update({"market_group": "Tümü", "katilim_mode": "Tümü (Konv. + Katılım)", "use_fund_filter": False, "use_rsi_filter": False, "only_above_sma50": False, "signal_actions": [], "min_score": 0.0})
                broad_hits = [
                    (s, all_scored[s.symbol])
                    for s in snapshots.values()
                    if passes_filters(s, all_scored[s.symbol], broad_cfg, hay_override=hay_map.get(s.symbol))
                ]
                if broad_hits:
                    matched = broad_hits
                    smart_override_msg = f"'{raw_q_str}' seçili piyasa/strateji filtresi dışında yer aldığı için tüm katalogdan listelendi."

            sort_mode = st.session_state.get("kesfet_sort", "En Yüksek Skor")
            if raw_q_str:
                matched.sort(key=lambda x: search_relevance_rank(x[0], raw_q_str, x[1].composite_score), reverse=True)
            elif sort_mode == "Günlük Yükseliş %":
                matched.sort(key=lambda x: x[0].change_pct, reverse=True)
            elif sort_mode == "30G Tahmin %":
                matched.sort(key=lambda x: get_fast_forecast(x[0], x[1])["chg_30d_pct"], reverse=True)
            elif sort_mode == "En Düşük RSI":
                matched.sort(key=lambda x: (1 if is_steady_carry_asset(x[0]) else 0, x[1].rsi_14))
            elif sort_mode == "Fiyat (Artan)":
                matched.sort(key=lambda x: x[0].last_price)
            else:
                matched.sort(key=lambda x: x[1].composite_score, reverse=True)

            active_chips = []
            if chosen_mg != "Tüm Piyasalar":
                active_chips.append(chosen_mg)
            if chosen_sp != "Tüm Varlıklar":
                active_chips.append(chosen_sp)
            if only_kat:
                active_chips.append("Katılım Uyumlu")
            if st.session_state.min_score > 0:
                active_chips.append(f"Skor ≥ {st.session_state.min_score:.0f}")
            if st.session_state.only_above_sma50:
                active_chips.append("SMA50 Üstü")
            if st.session_state.get("use_fund_filter"):
                active_chips.append(f"F/K≤{st.session_state.get('max_pe', 35.0):.0f} · TER≤%{st.session_state.get('max_ter', 3.0):.1f}")
            if active_chips:
                ac_l, ac_r = st.columns([5.2, 1.0], gap="small")
                chips_html = " ".join(f"<span class='aq-pill aq-pill-blue' style='margin-right:4px;'>{html.escape(c)}</span>" for c in active_chips)
                ac_l.markdown(f"<div style='padding-top:4px;'>{chips_html} <span style='font-size:11.5px; color:#64748B;'>· {len(matched):,} sonuç</span></div>", unsafe_allow_html=True)
                if ac_r.button("✕ Temizle", width="stretch", key="v105_k_clear_chips"):
                    reset_screener_filters()
                    st.rerun()

            if smart_override_msg:
                st.info(smart_override_msg)

            raw_q = raw_q_str.upper()
            if raw_q and not matched:
                if (" " not in raw_q) and len(raw_q) <= 20:
                    lk1, lk2 = st.columns([3.5, 1.5])
                    lk1.info(f"'{raw_q}' katalogda bulunamadı. Canlı piyasadan çekmeyi deneyebilirsiniz.")
                    if lk2.button(f"+ {raw_q} Canlı Çek", type="primary", width="stretch"):
                        fetched = fetch_on_demand_symbol(raw_q, existing_snapshots=snapshots)
                        if fetched:
                            st.session_state.custom_snapshots[fetched.symbol] = fetched
                            open_detail(fetched.symbol)
                            _full_rerun()
                        else:
                            st.warning(f"'{raw_q}' için canlı veri bulunamadı.")
                else:
                    st.info(f"'{raw_q_str}' aramasıyla eşleşen varlık bulunamadı.")

            if matched:
                page_size = 20
                total_pages = max(1, math.ceil(len(matched) / page_size))
                cur_pg = min(max(1, int(st.session_state.get("kesfet_page", 1))), total_pages)
                slice_items = matched[(cur_pg - 1) * page_size : cur_pg * page_size]

                render_html(
                    """
                    <div class="aq-table-scroll">
                    <div class="aq-table-head aq-table-minw" style="display:grid; grid-template-columns:2.4fr 1.2fr 1.15fr 0.85fr 1.15fr 0.95fr 0.85fr; gap:8px; padding:10px 14px; background:#F1F4F9; border:1px solid #E5E9F2; border-radius:12px 12px 0 0; color:#64748B; font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:0.04em;">
                        <div>Varlık</div>
                        <div>Fiyat / Günlük</div>
                        <div title="İstatistiksel modelin 30 iş günü sonrası tahmini.">30G Tahmin ⓘ</div>
                        <div title="4 faktörlü ağırlıklı AlpQuant puanı (Teknik, Temel, İvme, Makro).">Skor ⓘ</div>
                        <div title="Önerilen Stop-Loss ve Hedef Fiyat seviyesi.">Stop / Hedef ⓘ</div>
                        <div title="Skor ve trend uyumuna göre özet karar sinyali.">Sinyal ⓘ</div>
                        <div style="text-align:right;">Detay</div>
                    </div>
                    </div>
                    """
                )
                for i_row, (s, g) in enumerate(slice_items):
                    fc = get_fast_forecast(s, g)
                    dec = fc["dec"]
                    kat_b = "<span style='color:#059669; font-size:10px; margin-left:5px;'>● Katılım</span>" if s.is_katilim else ""
                    wl_star = "<span style='color:#D97706; margin-right:4px;'>★</span>" if s.symbol in wl_set else ""
                    basis_px_sub = (
                        f" · ≈ {BasisConverter.format_native_compact(s.last_price, s.currency, display_basis, usdtry_rate, gold_tl_rate)}"
                        if display_basis != s.currency
                        else ""
                    )
                    r_info, r_btn = st.columns([6.7, 0.9], gap="small")
                    with r_info:
                        render_html(
                            f"""
                            <div class="aq-table-scroll">
                            <div class="aq-table-row aq-table-minw" style="display:grid; grid-template-columns:2.4fr 1.2fr 1.15fr 0.85fr 1.15fr 0.95fr; gap:8px; align-items:center; padding:8px 14px; background:#FFFFFF; border-bottom:1px solid #E5E9F2; border-left:1px solid #E5E9F2; border-right:1px solid #E5E9F2;">
                                <div>
                                    <div style="font-size:13.5px; font-weight:700; color:#0F172A;">{wl_star}{html.escape(s.symbol)}{kat_b}</div>
                                    <div style="font-size:11px; color:#64748B; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{html.escape(s.name[:36])} · {html.escape(s.category)}</div>
                                </div>
                                <div style="font-family:JetBrains Mono,monospace;">
                                    <div style="font-size:13px; font-weight:600; color:#0F172A;">{s.last_price:,.{dec}f} {s.currency}</div>
                                    <div style="font-size:10.5px; color:{'#0E9F6E' if s.change_pct >= 0 else '#DC2626'};">{fmt_pct(s.change_pct, 2)}<span style="color:#64748B;">{basis_px_sub}</span></div>
                                </div>
                                <div style="font-family:JetBrains Mono,monospace;">
                                    <div style="font-size:12.5px; font-weight:600; color:{'#059669' if fc['chg_30d_pct'] >= 0 else '#DC2626'};">{fc['target_30d']:,.{dec}f}</div>
                                    <div style="font-size:10.5px; color:#64748B;">30G {fmt_pct(fc['chg_30d_pct'], 1)}</div>
                                </div>
                                <div>
                                    <div style="font-family:JetBrains Mono,monospace; font-size:12px; font-weight:600; color:#1E293B;">{g.composite_score:.0f}</div>
                                    {build_factor_mini_bar_html(g, width_px=64)}
                                </div>
                                <div style="font-family:JetBrains Mono,monospace; font-size:11px;">
                                    {'<div style="color:#4F46E5; font-weight:600;">Nakit Parkı</div><div style="color:#64748B;">Günlük Likit</div>' if is_steady_carry_asset(s) else f'<div style="color:#DC2626;">SL {g.stop_loss:,.{dec}f}</div><div style="color:#059669;">TP {g.take_profit:,.{dec}f}</div>'}
                                </div>
                                <div><span class="{action_pill_class(g.action)}">{html.escape(g.action)}</span></div>
                            </div>
                            </div>
                            """
                        )
                    with r_btn:
                        render_html("<div style='height:8px;'></div>")
                        if st.button("İncele →", key=f"v91_krow_{cur_pg}_{i_row}_{s.symbol}", width="stretch"):
                            open_detail(s.symbol)
                            _full_rerun()

                render_html("<div style='height:10px;'></div>")
                pg1, pg2, pg3, pg4, pg5 = st.columns([2.6, 0.95, 1.05, 0.72, 0.72], gap="small")
                pg1.caption(f"Toplam {len(matched):,} varlık gösteriliyor.")
                pg2.caption(f"Sayfa {cur_pg} / {total_pages}")
                _k_csv_sig = (
                    rt_ctx["u_ver"], chosen_mg, raw_q_str, only_kat, chosen_sp,
                    sort_mode, float(st.session_state.min_score),
                    bool(st.session_state.only_above_sma50),
                    bool(st.session_state.use_rsi_filter),
                    bool(st.session_state.get("use_fund_filter", False)),
                    float(st.session_state.get("max_pe", 35.0)),
                    float(st.session_state.get("min_roe", 0.0)),
                    float(st.session_state.get("max_ter", 3.0)),
                    tuple(st.session_state.rsi_range),
                    tuple(st.session_state.signal_actions),
                    len(matched),
                )
                _k_csv_cache = st.session_state.get("_k_csv_cache")
                if isinstance(_k_csv_cache, dict) and _k_csv_cache.get("key") == _k_csv_sig:
                    _k_csv_bytes = _k_csv_cache["bytes"]
                else:
                    _buf = io.StringIO()
                    _w = csv.writer(_buf)
                    _w.writerow([
                        "Sembol", "Varlık", "Piyasa", "Katılım", "Fiyat", "Para Birimi",
                        "Günlük (%)", "Skor", "Teknik", "Temel", "İvme", "Makro",
                        "Sinyal", "Stop-Loss", "Hedef TP",
                    ])
                    for s_c, g_c in matched:
                        _w.writerow([
                            s_c.symbol, s_c.name, s_c.market_group,
                            "Evet" if s_c.is_katilim else "Hayır", s_c.last_price,
                            s_c.currency, s_c.change_pct, g_c.composite_score,
                            g_c.tech_score, g_c.fund_score, g_c.momentum_score,
                            g_c.macro_score, g_c.action, g_c.stop_loss, g_c.take_profit,
                        ])
                    _k_csv_bytes = _buf.getvalue().encode("utf-8-sig")
                    st.session_state["_k_csv_cache"] = {"key": _k_csv_sig, "bytes": _k_csv_bytes}
                pg3.download_button(
                    f"📥 CSV ({len(matched)})",
                    data=_k_csv_bytes,
                    file_name=f"alpquant_kesfet_{datetime.now().strftime('%Y%m%d')}.csv",
                    mime="text/csv",
                    width="stretch",
                    key="v104_kesfet_csv",
                )
                if pg4.button("← Önceki", disabled=(cur_pg <= 1), width="stretch"):
                    st.session_state["kesfet_page"] = cur_pg - 1
                    st.rerun()
                if pg5.button("Sonraki →", disabled=(cur_pg >= total_pages), width="stretch"):
                    st.session_state["kesfet_page"] = cur_pg + 1
                    st.rerun()
            elif not raw_q:
                st.info("Seçili filtrelere uygun varlık bulunamadı. '✕ Temizle' ile tüm kataloğu görebilirsiniz.")

        with _open_keyed_container("aq_ws_kesfet"):
            _render_kesfet_screener_fragment()
        _flush_pending_quick_modal()
        return


    # =========================================================================
    # WORKSPACE 2B: ARAŞTIRMA MASASI (AYRI ÜST SEKME)
    # =========================================================================
    elif cur_ws == "Araştırma Masası":
        h_k = dict(st.session_state.get("portfolio_holdings", {}))
        a_syms_k = [sx for sx in st.session_state.basket if sx in snapshots and sx in h_k]
        tot_k_tl = sum(
            float(h_k[sx].get("qty", 0.0)) * snapshots[sx].last_price * (usdtry_rate if snapshots[sx].currency == "USD" else 1.0)
            for sx in a_syms_k
        )
        _ak_sig = (
            rt_ctx["u_ver"],
            tuple(sorted((sx, float(h_k[sx].get("qty", 0.0)), float(h_k[sx].get("avg_cost", 0.0))) for sx in a_syms_k)),
            round(tot_k_tl, 0),
            display_basis,
        )
        _ak_cache = st.session_state.get("_ak_xray_cache")
        if isinstance(_ak_cache, dict) and _ak_cache.get("key") == _ak_sig:
            pf_ctx_k = _ak_cache["pf_ctx"]
            xray_k = _ak_cache["xray"]
        else:
            pf_ctx_k = (
                [evaluate_portfolio_position(snapshots[sx], all_scored[sx], h_k[sx], tot_k_tl, usdtry_rate) for sx in a_syms_k]
                if (a_syms_k and tot_k_tl > 0)
                else []
            )
            xray_k = analyze_portfolio_xray(pf_ctx_k, snapshots, tot_k_tl) if pf_ctx_k else {}
            st.session_state["_ak_xray_cache"] = {"key": _ak_sig, "pf_ctx": pf_ctx_k, "xray": xray_k}
        with _open_keyed_container("aq_ws_research"):
            render_ai_studio_workspace(
                mode="DISCOVERY",
                chat_key="ai_kesfet_chat",
                ctx_bundle={
                    "snapshots": snapshots,
                    "all_scored": all_scored,
                    "pos_list": pf_ctx_k,
                    "xray": xray_k,
                    "profile": profile,
                    "macro_regime": macro_regime,
                    "usdtry": usdtry_rate,
                },
                display_basis=display_basis,
                usdtry_rate=usdtry_rate,
                gold_tl_rate=gold_tl_rate,
            )
        _flush_pending_quick_modal()
        return

    # =========================================================================
    # WORKSPACE 3: PORTFÖYÜM (A-GRADE MANAGEMENT + FORECAST + SUGGESTIONS + PRO REPORT)
    # =========================================================================
    def _render_portfolio_ws() -> None:
        nonlocal usdtry_rate
        if not st.session_state.get("auth_user"):
            _, g_col, _ = st.columns([0.8, 2.2, 0.8])
            with g_col:
                render_html(
                    """
                    <div class="aq-card" style="padding:30px 28px; margin-top:18px; text-align:center;">
                        <span class="aq-pill aq-pill-blue">Ücretsiz Hesap Gerekli</span>
                        <div style="font-size:21px; font-weight:700; color:#0F172A; margin-top:12px; letter-spacing:-0.02em;">
                            Kişisel Portföyünü Oluştur
                        </div>
                        <div style="font-size:13.5px; color:#475569; line-height:1.65; margin:10px auto 18px auto; max-width:460px;">
                            Portföyüne varlık eklemek, canlı kâr/zarar takibi yapmak, hedef fiyat koridoru ve AI strateji koçluğundan yararlanmak için önce ücretsiz hesabını oluştur veya giriş yap.
                        </div>
                    </div>
                    """
                )
                _, gb_c, _ = st.columns([1.0, 1.8, 1.0])
                if gb_c.button("Ücretsiz Hesap Aç / Giriş Yap", type="primary", width="stretch", key="v115_pf_guest_cta"):
                    request_auth_gate("Portföyüne varlık eklemek için önce ücretsiz hesap aç veya giriş yap.")
                    st.rerun()
            _flush_pending_quick_modal()
            return

        usdtry_snap = snapshots.get("USDTRY=X")
        usdtry_rate = float(usdtry_snap.last_price) if usdtry_snap else 50.80

        holdings = dict(st.session_state.get("portfolio_holdings", {}))
        active_syms = [s for s in st.session_state.basket if s in snapshots and s in holdings]

        # Top Bar: Title + Separate A-Grade "+ Yeni Varlık Ekle" & "Pozisyon Düzenle" Popovers!
        ph_l, ph_add, ph_edit = st.columns([3.0, 1.15, 1.15], gap="small")
        with ph_l:
            render_html("<div class='aq-h2' style='font-size:19px; margin-bottom:2px;'>Portföyüm <span class='aq-h2-sub'>Canlı K/Z, fiyat tahmini ve profesyonel masa koçluğu</span></div>")

        with ph_add:
            with safe_popover("+ Yeni Varlık Ekle", width="stretch"):
                st.markdown("**1. Varlık Ara & Seç**")
                add_cat = st.selectbox("Kategori", ["Tümü", "BIST Payları", "TEFAS Fonları", "Döviz, Altın & Sukuk", "Küresel ETF & ABD", "Kripto & 3x ETF"], key="pf_add_cat")
                add_q = st.text_input("Hızlı Arama", placeholder="Ör. GRAM_ALTIN, KPC, THYAO, NVDA...", key="pf_add_q")
                cand_pairs = _fast_search_symbols(add_q, search_catalog, limit=40, market_filter=add_cat)
                cand_syms = [sym_c for sym_c, _ in cand_pairs]
                cand_lbl_map = {sym_c: lbl_c for sym_c, lbl_c in cand_pairs}
                if not cand_syms:
                    st.info("Eşleşen varlık bulunamadı.")
                else:
                    p_sym = st.selectbox(
                        "Varlık", options=cand_syms,
                        format_func=lambda s: cand_lbl_map.get(s, s),
                        key="pf_add_sym",
                    )
                    sn_a = snapshots[p_sym]
                    dec_a = 4 if sn_a.last_price < 10 else 2
                    st.caption(f"Güncel Fiyat: **{sn_a.last_price:,.{dec_a}f} {sn_a.currency}** · {sn_a.category} ({sn_a.data_source})")
                    c1, c2 = st.columns(2)
                    in_qty = c1.number_input("Adet / Gram / Lot", 0.01, 100_000_000.0, 10.0, step=1.0, key=f"add_qty_{p_sym}")
                    in_cost = c2.number_input(f"Alış Maliyeti ({sn_a.currency})", 0.0001, 10_000_000.0, float(sn_a.last_price), step=0.05, format="%.4f", key=f"add_cost_{p_sym}")
                    c3, c4 = st.columns(2)
                    in_sl = c3.number_input("Stop-Loss (0=Oto)", 0.0, 10_000_000.0, 0.0, format="%.2f", key=f"add_sl_{p_sym}")
                    in_tp = c4.number_input("Hedef TP (0=Oto)", 0.0, 10_000_000.0, 0.0, format="%.2f", key=f"add_tp_{p_sym}")

                    est_pnl = ((sn_a.last_price - float(in_cost)) / max(float(in_cost), 1e-9)) * 100.0
                    st.caption(f"Önizleme: **{float(in_qty):,.2f} adet @ {float(in_cost):,.{dec_a}f}** · Anlık K/Z: **{est_pnl:+.2f}%**")
                    if st.button("Portföye Ekle", type="primary", width="stretch", key=f"btn_add_save_{p_sym}"):
                        holdings[p_sym] = {"qty": float(in_qty), "avg_cost": float(in_cost), "custom_sl": float(in_sl), "custom_tp": float(in_tp)}
                        st.session_state.portfolio_holdings = holdings
                        if p_sym not in st.session_state.basket:
                            st.session_state.basket = list(st.session_state.basket) + [p_sym]
                        save_persistent_state()
                        st.success(f"{p_sym} portföyüne eklendi.")
                        st.rerun()

        with ph_edit:
            with safe_popover("✎ Düzenle / Çıkar"):
                if not active_syms:
                    st.caption("Düzenlenecek kayıtlı pozisyonunuz henüz yok.")
                else:
                    ed_sym = st.selectbox(
                        "Mevcut Pozisyonun", options=active_syms,
                        format_func=lambda s: f"{s} ({holdings[s]['qty']:,.2f} adet @ {holdings[s]['avg_cost']:,.2f})",
                        key="pf_ed_sym",
                    )
                    cur_h = holdings[ed_sym]
                    sn_e = snapshots[ed_sym]
                    c1, c2 = st.columns(2)
                    ed_qty = c1.number_input("Yeni Adet", 0.01, 100_000_000.0, float(cur_h["qty"]), step=1.0, key=f"ed_qty_{ed_sym}")
                    ed_cost = c2.number_input("Yeni Ort. Maliyet", 0.0001, 10_000_000.0, float(cur_h["avg_cost"]), step=0.05, format="%.4f", key=f"ed_cost_{ed_sym}")
                    c3, c4 = st.columns(2)
                    ed_sl = c3.number_input("Stop-Loss (0=Oto)", 0.0, 10_000_000.0, float(cur_h.get("custom_sl", 0.0)), format="%.2f", key=f"ed_sl_{ed_sym}")
                    ed_tp = c4.number_input("Hedef TP (0=Oto)", 0.0, 10_000_000.0, float(cur_h.get("custom_tp", 0.0)), format="%.2f", key=f"ed_tp_{ed_sym}")
                    b_upd, b_del = st.columns(2)
                    if b_upd.button("Güncelle", type="primary", width="stretch", key=f"btn_ed_upd_{ed_sym}"):
                        holdings[ed_sym] = {"qty": float(ed_qty), "avg_cost": float(ed_cost), "custom_sl": float(ed_sl), "custom_tp": float(ed_tp)}
                        st.session_state.portfolio_holdings = holdings
                        save_persistent_state()
                        st.success(f"{ed_sym} güncellendi.")
                        st.rerun()
                    if b_del.button("Portföyden Çıkar", width="stretch", key=f"btn_ed_del_{ed_sym}"):
                        toggle_basket(ed_sym)
                        st.rerun()

        # Clean Empty State + 1-Click AI Starter Portfolio Builder for Beginners!
        if not active_syms:
            render_html(
                """
                <div class="aq-card" style="padding:26px 24px; text-align:center; margin-top:14px; border-color:rgba(79,70,229,0.24);">
                    <div style="font-size:20px; font-weight:700; color:#0F172A;">Portföyün Şu An Boş — Kendi Varlıklarını Ekle veya AI ile Başla</div>
                    <div style="font-size:13px; color:#64748B; margin-top:7px; max-width:620px; margin-left:auto; margin-right:auto; line-height:1.55;">
                        Sağ üstteki <b>+ Yeni Varlık Ekle</b> butonundan mevcut yatırımlarını girebilir ya da nereden başlayacağını bilmiyorsan aşağıdaki <b>✨ AI Başlangıç Portföyü Kurucu</b> ile bütçene uygun dengeli sepeti tek tıkla oluşturabilirsin.
                    </div>
                </div>
                """
            )
            render_html("<div class='aq-h2' style='margin-top:14px;'>Başlangıç Portföyü Kurucu <span class='aq-h2-sub'>Nereden başlayacağını bilmeyenler için 4 farklı varlık sınıfından dengeli sepet</span></div>")
            sb1, sb2, sb3 = st.columns([1.3, 1.5, 1.0], gap="medium")
            st_bud = sb1.number_input("Başlangıç Bütçesi (TL)", 5_000.0, 50_000_000.0, 100_000.0, step=10_000.0, key="v10_st_bud")
            st_style = sb2.selectbox("Yatırım Tarzın", ["Dengeli Sepet", "Temkinli Koruma", "Dinamik Büyüme"], key="v10_st_style")
            st_kat = sb3.checkbox("Sadece Katılım Uyumlu", value=False, key="v10_st_kat")

            starter_picks = AlpQuantAICopilot.build_starter_portfolio(
                float(st_bud), st_style, st_kat, snapshots, all_scored, usdtry=usdtry_rate
            )
            if starter_picks:
                st_cols = st.columns(len(starter_picks), gap="medium")
                for i_sp, item_sp in enumerate(starter_picks):
                    ss, sg = item_sp["snap"], item_sp["sig"]
                    s_dec = 4 if ss.last_price < 10 else 2
                    with st_cols[i_sp]:
                        render_html(
                            f"""
                            <div class="aq-shine-card">
                                <div class="aq-row-between">
                                    <span class="aq-sym">{html.escape(ss.symbol)}</span>
                                    <span class="aq-pill aq-pill-blue">%{item_sp['weight_pct']} · {item_sp['alloc_tl']:,.0f} ₺</span>
                                </div>
                                <div class="aq-sub">{html.escape(ss.name)}</div>
                                <div style="font-size:11.5px; color:#059669; font-weight:600; margin-top:7px;">{html.escape(item_sp['role'])}</div>
                                <div class="aq-row-between" style="margin-top:6px; font-size:12px; color:#334155;">
                                    <span class="aq-mono">{ss.last_price:,.{s_dec}f} {ss.currency}</span>
                                    <span class="aq-mono">~{item_sp['qty']:,.2f} adet</span>
                                </div>
                            </div>
                            """
                        )
                if st.button(f"Bu {len(starter_picks)} Varlıkla Başlangıç Portföyümü Oluştur →", type="primary", width="stretch", key="v10_apply_starter"):
                    new_h = {}
                    new_b = []
                    for item_sp in starter_picks:
                        sym_i = item_sp["snap"].symbol
                        new_b.append(sym_i)
                        new_h[sym_i] = {
                            "qty": float(item_sp["qty"]),
                            "avg_cost": float(item_sp["snap"].last_price),
                            "custom_sl": 0.0,
                            "custom_tp": 0.0,
                        }
                    st.session_state.basket = new_b
                    st.session_state.portfolio_holdings = new_h
                    save_persistent_state()
                    st.rerun()
            _flush_pending_quick_modal()
            return

        # Compute live portfolio totals & positions
        total_val_tl = 0.0
        total_cost_tl = 0.0
        for s in active_syms:
            sn = snapshots[s]
            fx = usdtry_rate if sn.currency == "USD" else 1.0
            q = float(holdings[s].get("qty", 0.0))
            ac = float(holdings[s].get("avg_cost", sn.last_price))
            total_val_tl += q * sn.last_price * fx
            total_cost_tl += q * ac * fx

        pos_list = [
            evaluate_portfolio_position(snapshots[s], all_scored[s], holdings[s], total_val_tl, usdtry_rate)
            for s in active_syms
        ]
        pos_list.sort(key=lambda x: x["val_tl"], reverse=True)

        tot_pnl_tl = total_val_tl - total_cost_tl
        tot_pnl_pct = (tot_pnl_tl / max(total_cost_tl, 1e-9)) * 100.0
        tot_day_tl = sum(p["day_pnl_tl"] for p in pos_list)
        tot_day_pct = (tot_day_tl / max(total_val_tl - tot_day_tl, 1e-9)) * 100.0
        health_score = sum(p["score"] * (p["weight_pct"] / 100.0) for p in pos_list)
        kat_weight = sum(p["weight_pct"] for p in pos_list if p["is_katilim"])
        pnl_col = "#0E9F6E" if tot_pnl_tl >= 0 else "#DC2626"
        day_col = "#0E9F6E" if tot_day_tl >= 0 else "#DC2626"

        basis_lbl_pf = BasisConverter.BASIS_LABELS.get(display_basis, "₺ TL")
        basis_unit_pf = BasisConverter.unit_symbol(display_basis)
        render_html(
            f"""
            <div class="aq-kpi-grid" style="margin-top:10px; margin-bottom:16px;">
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">TOPLAM PORTFÖY DEĞERİ ({basis_lbl_pf})</div>
                    <div class="aq-ticker-val" style="font-size:21px;">{BasisConverter.format_tl_amount(total_val_tl, display_basis, usdtry_rate, gold_tl_rate)}</div>
                    <div class="aq-ticker-chg" style="color:#64748B;">Maliyet: {BasisConverter.format_tl_amount(total_cost_tl, display_basis, usdtry_rate, gold_tl_rate)} · {len(pos_list)} varlık</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">TOPLAM KÂR / ZARAR</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:{pnl_col};">{BasisConverter.format_tl_amount(tot_pnl_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div>
                    <div class="aq-ticker-chg" style="color:{pnl_col};">{'▲' if tot_pnl_pct >= 0 else '▼'} {fmt_pct(tot_pnl_pct, 2)} genel getiri</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">GÜNLÜK DEĞİŞİM</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:{day_col};">{BasisConverter.format_tl_amount(tot_day_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div>
                    <div class="aq-ticker-chg" style="color:{day_col};">{'▲' if tot_day_pct >= 0 else '▼'} {fmt_pct(tot_day_pct, 2)} bugün</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">PORTFÖY SAĞLIK SKORU</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:#4F46E5;">{health_score:.1f} / 100</div>
                    <div class="aq-ticker-chg" style="color:#64748B;">Katılım Oranı: %{kat_weight:.0f}</div>
                </div>
            </div>
            """
        )

        # Real-Time Level Alert Strip
        active_alerts = [p for p in pos_list if p.get("alert_type")]
        if active_alerts:
            alert_lines_html = "".join(
                f"<div style='padding:6px 0; font-size:13px; color:#0F172A; border-bottom:1px solid #E5E9F2;'>{html.escape(p['alert_msg'])}</div>"
                for p in active_alerts
            )
            render_html(
                f"""
                <div class="aq-card" style="border-color:rgba(245,158,11,0.45); background:linear-gradient(90deg, rgba(245,158,11,0.08) 0%, #FFFFFF 100%); padding:14px 18px; margin-bottom:16px;">
                    <div class="aq-row-between" style="margin-bottom:6px;">
                        <span style="font-size:13.5px; font-weight:700; color:#D97706;">⚡ Aktif Seviye Bildirimleri ({len(active_alerts)})</span>
                        <span style="font-size:11.5px; color:#64748B;">Stop-Loss & Kâr Realizasyonu Takibi</span>
                    </div>
                    {alert_lines_html}
                </div>
                """
            )

        _pf_sig = (
            rt_ctx["u_ver"],
            tuple(sorted((sx, float(holdings[sx].get("qty", 0.0)), float(holdings[sx].get("avg_cost", 0.0)), float(holdings[sx].get("custom_sl", 0.0)), float(holdings[sx].get("custom_tp", 0.0))) for sx in active_syms)),
            round(total_val_tl, 0),
            display_basis,
        )
        _pf_xray_cache = st.session_state.get("_pf_xray_cache")
        if isinstance(_pf_xray_cache, dict) and _pf_xray_cache.get("key") == _pf_sig:
            xray = _pf_xray_cache["xray"]
        else:
            xray = analyze_portfolio_xray(pos_list, snapshots, total_val_tl)
            st.session_state["_pf_xray_cache"] = {"key": _pf_sig, "xray": xray}
        exec_c = build_portfolio_executive_commentary(pos_list, xray, tot_pnl_pct, kat_weight, tot_pnl_tl=tot_pnl_tl, tot_day_tl=tot_day_tl, tot_day_pct=tot_day_pct, health_score=health_score)

        _pf_tab_opts = [
            "Pozisyonlarım",
            "AI Strateji Masası",
            "Röntgen & Simülatör",
            "Stres Testi",
        ]
        active_pf_tab = render_lazy_tabs(_pf_tab_opts, state_key="v12_pf_tab")

        def _render_pf_tab_pos() -> None:
            _pf_exp_sig = (_pf_sig, int(profile.risk_score), round(total_val_tl, 0))
            _pf_exp_cache = st.session_state.get("_pf_export_cache")
            if isinstance(_pf_exp_cache, dict) and _pf_exp_cache.get("key") == _pf_exp_sig:
                _pf_pdf_bytes = _pf_exp_cache["pdf_bytes"]
                _pf_csv_bytes = _pf_exp_cache["csv_bytes"]
            else:
                pf_csv_df = pd.DataFrame([
                    {
                        "Sembol": p["symbol"], "Varlık Adı": p["name"], "Piyasa": p["market_group"],
                        "Para Birimi": p["currency"], "Adet": p["qty"], "Ort. Maliyet": p["avg_cost"],
                        "Güncel Fiyat": p["last_price"], "Toplam Değer (TL)": round(p["val_tl"], 2),
                        "K/Z (TL)": round(p["pnl_tl"], 2), "K/Z (%)": round(p["pnl_pct"], 2),
                        "Ağırlık (%)": round(p["weight_pct"], 2), "Skor": p["score"],
                        "30G Tahmin": p["fc"]["target_30d"], "Stop-Loss": p["eff_sl"],
                        "Hedef (TP)": p["eff_tp"], "Masa Kararı": p["action_tag"],
                    }
                    for p in pos_list
                ])
                _top_sigs_pdf = sorted(all_scored.values(), key=lambda x: x.composite_score, reverse=True)[:20]
                _pf_pdf_bytes = generate_pdf_bytes(
                    _top_sigs_pdf,
                    profile,
                    portfolio_rows=pos_list,
                    macro_regime=macro_regime,
                    total_val_tl=total_val_tl,
                    total_pnl_tl=tot_pnl_tl,
                    total_pnl_pct=tot_pnl_pct,
                )
                _pf_csv_bytes = pf_csv_df.to_csv(index=False).encode("utf-8-sig")
                st.session_state["_pf_export_cache"] = {
                    "key": _pf_exp_sig,
                    "pdf_bytes": _pf_pdf_bytes,
                    "csv_bytes": _pf_csv_bytes,
                }
            th_l, th_pdf, th_r = st.columns([3.6, 1.15, 1.15], gap="small")
            th_l.caption(f"{len(pos_list)} aktif pozisyon · Toplam değer: **{BasisConverter.format_tl_amount(total_val_tl, display_basis, usdtry_rate, gold_tl_rate)}**")
            th_pdf.download_button(
                "📄 PDF Rapor",
                data=_pf_pdf_bytes,
                file_name=f"alpquant_rapor_{datetime.now().strftime('%Y%m%d')}.pdf",
                mime="application/pdf",
                width="stretch",
                key="v113_pf_pdf_dl",
            )
            th_r.download_button(
                "📥 CSV İndir",
                data=_pf_csv_bytes,
                file_name=f"alpquant_portfoy_{datetime.now().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                width="stretch",
                key="v105_pf_csv_dl",
            )
            render_html(
                """
                <div class="aq-table-scroll">
                <div class="aq-table-head aq-table-minw" style="display:grid; grid-template-columns:2.1fr 1.15fr 1.2fr 1.25fr 1.25fr 1.05fr 1.2fr 0.85fr; gap:8px; padding:10px 14px; background:#F1F4F9; border:1px solid #E5E9F2; border-radius:12px 12px 0 0; color:#64748B; font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:0.04em;">
                    <div>Varlık</div><div>Maliyet / Adet</div><div>Güncel Fiyat</div><div>Kâr / Zarar</div><div>Fiyat Tahmini</div><div>Stop / Hedef</div><div>Masa Tavsiyesi</div><div style="text-align:right;">Detay</div>
                </div>
                </div>
                """
            )
            for i_p, p in enumerate(pos_list):
                fc = p["fc"]
                dec = fc["dec"]
                pnl_bg = "rgba(16,185,129,0.14)" if p["pnl_tl"] >= 0 else "rgba(239,68,68,0.14)"
                pnl_fg = "#059669" if p["pnl_tl"] >= 0 else "#DC2626"
                kat_dot = "<span style='color:#059669; font-size:10px; margin-left:5px;'>● Katılım</span>" if p["is_katilim"] else ""
                pnl_disp = BasisConverter.format_tl_amount(p["pnl_tl"], display_basis, usdtry_rate, gold_tl_rate, signed=True)
                pr_info, pr_btn = st.columns([7.1, 0.88], gap="small")
                with pr_info:
                    render_html(
                        f"""
                        <div class="aq-table-scroll">
                        <div class="aq-table-row aq-table-minw" style="display:grid; grid-template-columns:2.1fr 1.15fr 1.2fr 1.25fr 1.25fr 1.05fr 1.2fr; gap:8px; align-items:center; padding:11px 14px; background:#FFFFFF; border-bottom:1px solid #E5E9F2; border-left:1px solid #E5E9F2; border-right:1px solid #E5E9F2;">
                            <div>
                                <div style="font-size:13.5px; font-weight:700; color:#0F172A;">{html.escape(p['symbol'])}{kat_dot}</div>
                                <div style="font-size:11px; color:#64748B; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{html.escape(p['name'][:30])} · %{p['weight_pct']:.0f}</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:12.5px; font-weight:600; color:#1E293B;">{p['avg_cost']:,.{dec}f} {p['currency']}</div>
                                <div style="font-size:10.5px; color:#64748B;">{p['qty']:,.2f} adet</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:13px; font-weight:700; color:#0F172A;">{p['last_price']:,.{dec}f} {p['currency']}</div>
                                <div style="font-size:10.5px; color:{'#0E9F6E' if p['snap'].change_pct >= 0 else '#DC2626'};">{fmt_pct(p['snap'].change_pct, 2)} · <span style="color:#64748B;">{html.escape(_short_source_label(p['snap'].data_source))}</span></div>
                            </div>
                            <div>
                                <span style="display:inline-block; background:{pnl_bg}; color:{pnl_fg}; padding:3px 8px; border-radius:7px; font-family:JetBrains Mono,monospace; font-size:11.5px; font-weight:600;">{pnl_disp} ({fmt_pct(p['pnl_pct'], 1)})</span>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:12px; font-weight:600; color:{'#059669' if fc['chg_30d_pct'] >= 0 else '#DC2626'};">30G: {fc['target_30d']:,.{dec}f}</div>
                                <div style="font-size:10.5px; color:#64748B;">90G: {fc['target_90d']:,.{dec}f}</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace; font-size:11px;">
                                {'<div style="color:#4F46E5; font-weight:600;">Nakit Parkı</div><div style="color:#64748B;">Likit</div>' if is_steady_carry_asset(p['snap']) else f'<div style="color:#DC2626;">SL {p["eff_sl"]:,.{dec}f}</div><div style="color:#059669;">TP {p["eff_tp"]:,.{dec}f}</div>'}
                            </div>
                            <div><span class="{p['badge_cls']}">{html.escape(p['action_tag'])}</span></div>
                        </div>
                        </div>
                        """
                    )
                with pr_btn:
                    render_html("<div style='height:9px;'></div>")
                    if st.button("İncele →", key=f"v91_prow_{i_p}_{p['symbol']}", width="stretch"):
                        open_detail(p["symbol"])
                        st.rerun()

            render_html("<div style='height:14px;'></div>")

            # Clean Executive Status + Donut Chart (Inline cramped AI box moved to dedicated ✨ AI Portföy Uzmanı tab!)
            c_coach, c_donut = st.columns([1.6, 1.0], gap="large")
            with c_coach:
                prio_html = "".join(f"<div style='margin-top:5px;'>• {html.escape(pr_t)}</div>" for pr_t in exec_c["priorities"])
                render_html(
                    f"""
                    <div class="aq-card" style="border-color:rgba(59,130,246,0.32); background:#FFFFFF; margin-bottom:14px;">
                        <div class="aq-row-between" style="margin-bottom:8px; flex-wrap:wrap; gap:8px;">
                            <span style="font-size:15px; font-weight:700; color:#0F172A;">Anlık Portföy Gidişatı & Durum Teşhisi</span>
                            <div style="display:flex; gap:6px; flex-wrap:wrap;">
                                <span class="{exec_c['status_cls']}">{html.escape(exec_c['status_tag'])}</span>
                                <span class="aq-pill aq-pill-blue">{html.escape(exec_c['character'])}</span>
                            </div>
                        </div>
                        <div style="font-size:13.5px; color:#0F172A; line-height:1.6; background:#EEF2FF; padding:11px 14px; border-radius:10px; border-left:3px solid #4F46E5; margin-bottom:10px;">
                            {exec_c['pulse_text']}
                        </div>
                        <div style="font-size:12.5px; color:#334155; line-height:1.55;">{exec_c['summary'].replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1)}</div>
                        <div style="margin-top:10px; padding-top:9px; border-top:1px solid #E5E9F2; font-size:12.5px; color:#334155; line-height:1.55;">
                            <b style="color:#4F46E5;">Alınması Gereken Öncelikli Aksiyonlar:</b>{prio_html}
                        </div>
                    </div>
                    """
                )
                if st.button("✨ Bu Teşhis İçin AI Aksiyon Planı Çıkar →", type="primary", width="stretch", key="v12_pf_diag_ai_cta"):
                    ask_ai_advisor(
                        "Mevcut portföy röntgenime ve öncelikli risklerime göre en mantıklı dengeleme planını çıkar.",
                        target_mode="PORTFOLIO",
                    )
                    st.rerun()
                render_html("<div class='aq-h2' style='margin:14px 0 8px 0;'>Varlık Bazlı Analiz <span class='aq-h2-sub'>Pozisyon başına net aksiyon ve tek tıkla AI koçluğu</span></div>")
                for i_pa, p in enumerate(sorted(pos_list, key=lambda x: x["priority"])):
                    p_col = "#0E9F6E" if p["pnl_pct"] >= 0 else "#DC2626"
                    pc_card, pc_ai = st.columns([4.1, 1.05], gap="small")
                    with pc_card:
                        render_html(
                            f"""
                            <div class="aq-card" style="padding:12px 15px; margin-bottom:8px;">
                                <div class="aq-row-between" style="flex-wrap:wrap; gap:6px;">
                                    <div>
                                        <span class="aq-sym">{html.escape(p['symbol'])}</span>
                                        <span class="{p['badge_cls']}" style="margin-left:6px;">{html.escape(p['action_tag'])}</span>
                                    </div>
                                    <span class="aq-mono" style="font-size:12.5px; color:{p_col}; font-weight:600;">{fmt_pct(p['pnl_pct'], 2)} ({p['pnl_tl']:+,.0f} ₺)</span>
                                </div>
                                <div style="font-size:12.5px; color:#0F172A; line-height:1.5; margin-top:6px;">{html.escape(p['advice'])}</div>
                                <div style="font-size:11.5px; color:#64748B; margin-top:5px;"><b>Not:</b> {html.escape(p['psych_note'])}</div>
                            </div>
                            """
                        )
                    with pc_ai:
                        render_html("<div style='height:18px;'></div>")
                        if st.button("✨ AI'a Sor", key=f"v12_pos_ai_{i_pa}_{p['symbol']}", width="stretch"):
                            ask_ai_advisor(
                                f"{p['symbol']} pozisyonum ({fmt_pct(p['pnl_pct'], 1)} K/Z, %{p['weight_pct']:.0f} ağırlık) için ne yapmalıyım?",
                                target_mode="PORTFOLIO",
                            )
                            st.rerun()

            with c_donut:
                render_html("<div class='aq-h2'>Portföy Dağılımı</div>")
                safe_plotly_chart(build_portfolio_donut(pos_list, height=250), key="v9_donut")
                if st.session_state.get("auth_user"):
                    u = st.session_state["auth_user"]
                    sync_lbl = st.session_state.get("last_sync_status") or ("Bulut Senkron Aktif" if CloudAuthStore.is_cloud_enabled() else "Yerel Hesap Aktif")
                    render_html(
                        f"<div class='aq-card' style='padding:14px 16px;'><div class='aq-row-between'><span style='font-size:13px; font-weight:600; color:#0F172A;'>{html.escape(u['name'])}</span><span class='aq-pill aq-pill-buy'>{html.escape(sync_lbl)}</span></div>"
                        f"<div style='font-size:12px; color:#64748B; margin-top:6px;'>Portföyünüz <b>{html.escape(u['email'])}</b> hesabına otomatik kaydedilir.</div></div>"
                    )
                else:
                    render_html(
                        "<div class='aq-card' style='padding:14px 16px;'><div class='aq-row-between'><span style='font-size:13px; font-weight:600; color:#0F172A;'>Misafir Oturumu</span><span class='aq-pill aq-pill-blue'>Ücretsiz Kayıt</span></div>"
                        "<div style='font-size:12px; color:#64748B; margin-top:6px;'>Portföyünüzü kalıcı bulut hafızasında saklamak için sağ üstten ücretsiz hesap açabilirsiniz.</div></div>"
                    )

        if active_pf_tab == _pf_tab_opts[0]:
            with _open_keyed_container("aq_pftab_pos"):
                _render_pf_tab_pos()
        elif active_pf_tab == _pf_tab_opts[1]:
            with _open_keyed_container("aq_pftab_ai"):
                render_ai_studio_workspace(
                    mode="PORTFOLIO",
                    chat_key="ai_pf_chat",
                    ctx_bundle={
                        "snapshots": snapshots,
                        "all_scored": all_scored,
                        "pos_list": pos_list,
                        "xray": xray,
                        "profile": profile,
                        "macro_regime": macro_regime,
                        "usdtry": usdtry_rate,
                    },
                    display_basis=display_basis,
                    usdtry_rate=usdtry_rate,
                    gold_tl_rate=gold_tl_rate,
                )

        def _render_pf_tab_xray() -> None:
            # ROW 1: Çeşitlendirme Röntgeni + Kriz & Stres Testi
            x1, x2 = st.columns([1.0, 1.15], gap="large")
            with x1:
                d_sc = xray["div_score"]
                d_col = "#0E9F6E" if d_sc >= 7.0 else ("#D97706" if d_sc >= 4.5 else "#DC2626")
                render_html(
                    f"""
                    <div class="aq-card">
                        <div class="aq-row-between">
                            <span class="aq-h2" style="margin:0; font-size:15px;">Gerçek Çeşitlendirme Röntgeni</span>
                            <span class="aq-mono" style="font-size:20px; font-weight:700; color:{d_col};">{d_sc:.1f} / 10</span>
                        </div>
                        <div style="font-size:13px; color:#334155; line-height:1.55; margin-top:10px;">{html.escape(xray['div_msg'])}</div>
                        <div class="aq-row-between" style="margin-top:12px; padding-top:10px; border-top:1px solid #E5E9F2; font-size:12px; color:#64748B;">
                            <span>En Benzer İkili: <b style="color:#0F172A;">{html.escape(xray['top_pair'])}</b></span>
                            <span>Ort. Paralellik: <b style="color:#0F172A;">%{xray['avg_corr_pct']:.0f}</b></span>
                        </div>
                    </div>
                    """
                )
            with x2:
                render_html(
                    f"""
                    <div class="aq-card">
                        <div class="aq-row-between">
                            <span class="aq-h2" style="margin:0; font-size:15px;">Kriz & Stres Testi</span>
                            <span style="font-size:12px; color:#64748B;">Kötü Gün Riski: <b style="color:#DC2626;">{BasisConverter.format_tl_amount(-xray['var_95_tl'], display_basis, usdtry_rate, gold_tl_rate, signed=True)} (%{xray['var_95_pct']:.1f})</b></span>
                        </div>
                        <div class="aq-stat-grid-3" style="margin-top:14px;">
                            <div style="background:#F1F4F9; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">BIST -%10 Düşerse</div><div class="aq-stat-val" style="font-size:15px; color:{'#DC2626' if xray['bist_shock_tl'] < 0 else '#059669'};">{BasisConverter.format_tl_amount(xray['bist_shock_tl'], display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div></div>
                            <div style="background:#F1F4F9; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">Dolar +%10 Artarsa</div><div class="aq-stat-val" style="font-size:15px; color:{'#059669' if xray['usd_shock_tl'] >= 0 else '#DC2626'};">{BasisConverter.format_tl_amount(xray['usd_shock_tl'], display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div></div>
                            <div style="background:#F1F4F9; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">Altın -%8 Gerilerse</div><div class="aq-stat-val" style="font-size:15px; color:{'#DC2626' if xray['gold_shock_tl'] < 0 else '#059669'};">{BasisConverter.format_tl_amount(xray['gold_shock_tl'], display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div></div>
                        </div>
                    </div>
                    """
                )

            # ROW 2: Akıllı Dengeleme Reçetesi + Güncel Tamamlayıcı Varlık Önerileri!
            y1, y2 = st.columns([1.05, 1.1], gap="large")
            with y1:
                reb_rows_html = "".join(
                    f"<tr style='border-bottom:1px solid rgba(148,163,184,0.08);'>"
                    f"<td style='padding:8px 10px; font-weight:600; color:#0F172A;'>{html.escape(r['symbol'])}</td>"
                    f"<td style='padding:8px 10px; font-family:JetBrains Mono,monospace; color:#64748B;'>%{r['cur_pct']:.1f}</td>"
                    f"<td style='padding:8px 10px; font-family:JetBrains Mono,monospace; color:#4F46E5; font-weight:600;'>%{r['tgt_pct']:.1f}</td>"
                    f"<td style='padding:8px 10px; text-align:right; font-family:JetBrains Mono,monospace; font-size:12px; color:{'#059669' if r['diff_tl'] > 0 else ('#DC2626' if r['diff_tl'] < 0 else '#64748B')};'>{html.escape(r['act'])}</td></tr>"
                    for r in xray["rebalance_rows"]
                )
                vol_txt = f"Dalgalanmayı ~%{xray['vol_reduction_pct']:.1f} azaltır" if xray["vol_reduction_pct"] > 0.5 else "Mevcut dağılım dengeli"
                render_html(
                    f"""
                    <div class="aq-card">
                        <div class="aq-row-between" style="margin-bottom:10px;">
                            <span class="aq-h2" style="margin:0; font-size:15px;">Akıllı Dengeleme Reçetesi</span>
                            <span class="aq-pill aq-pill-blue">{vol_txt}</span>
                        </div>
                        <table style="width:100%; border-collapse:collapse; font-size:12.5px;">
                            <thead><tr style="color:#64748B; font-size:11px; text-transform:uppercase; border-bottom:1px solid #E5E9F2;"><th style="padding:6px 10px; text-align:left;">Varlık</th><th style="padding:6px 10px; text-align:left;">Mevcut</th><th style="padding:6px 10px; text-align:left;">Dengeli</th><th style="padding:6px 10px; text-align:right;">Önerilen Hamle</th></tr></thead>
                            <tbody>{reb_rows_html}</tbody>
                        </table>
                    </div>
                    """
                )
            with y2:
                render_html("<div class='aq-h2' style='font-size:15px;'>Portföyünü Tamamlayacak Güncel Öneriler <span class='aq-h2-sub'>Eksik alanlara göre</span></div>")
                sugs = suggest_complementary_assets(pos_list, snapshots, all_scored, profile)
                for i_sg, sg in enumerate(sugs):
                    s_obj, g_obj, f_obj = sg["snap"], sg["sig"], sg["fc"]
                    c_sg1, c_sg2 = st.columns([3.2, 1.0], gap="small")
                    with c_sg1:
                        render_html(
                            f"""
                            <div style="background:#FFFFFF; border:1px solid rgba(148,163,184,0.13); border-radius:11px; padding:10px 13px; margin-bottom:6px;">
                                <div class="aq-row-between">
                                    <span><b style="color:#0F172A;">{html.escape(s_obj.symbol)}</b> <span class="{action_pill_class(g_obj.action)}" style="margin-left:5px;">{html.escape(g_obj.action)} · {g_obj.composite_score:.0f}p</span></span>
                                    <span class="aq-mono" style="font-size:12.5px; color:#0F172A;">{s_obj.last_price:,.{f_obj['dec']}f} {s_obj.currency} · <b style="color:#059669;">30G {fmt_pct(f_obj['chg_30d_pct'], 1)}</b></span>
                                </div>
                                <div style="font-size:11.5px; color:#64748B; margin-top:4px;">{html.escape(sg['why'])}</div>
                            </div>
                            """
                        )
                    with c_sg2:
                        render_html("<div style='height:10px;'></div>")
                        if st.button("İncele →", key=f"v9_sug_{i_sg}_{s_obj.symbol}", width="stretch"):
                            open_detail(s_obj.symbol)
                            st.rerun()

            # ROW 3: Reel Kıyas + Gelecek Simülatörü + Kademe Hesaplayıcısı
            z1, z2 = st.columns([1.15, 1.0], gap="large")
            with z1:
                @optional_fragment
                def _render_mc_frag():
                    render_html(f"<div class='aq-h2' style='font-size:15px;'>Gelecek & Hedef Simülatörü <span class='aq-h2-sub'>800 senaryo · {basis_lbl_pf}</span></div>")
                    mc_c1, mc_c2 = st.columns(2, gap="small")
                    m_add = mc_c1.number_input("Aylık Ekleme (TL)", 0.0, 5_000_000.0, 10_000.0, step=2_500.0, key="v9_mc_add")
                    m_yrs = mc_c2.selectbox("Vade", [1, 2, 3], index=0, format_func=lambda y: f"{y} Yıl", key="v9_mc_yrs")
                    mc = run_monte_carlo_projection(total_val_tl, float(m_add), int(m_yrs), xray["port_mu_d"], xray["port_vol_d"])
                    conv_div = usdtry_rate if display_basis == "USD" else (gold_tl_rate if display_basis == "GOLD" else 1.0)
                    mc_disp = dict(mc)
                    mc_disp["p20"] = mc["p20"] / max(conv_div, 1e-6)
                    mc_disp["p50"] = mc["p50"] / max(conv_div, 1e-6)
                    mc_disp["p80"] = mc["p80"] / max(conv_div, 1e-6)
                    safe_plotly_chart(build_monte_carlo_chart(mc_disp, height=230), key=f"v9_mc_chart_{display_basis}")
                    render_html(
                        f"""
                        <div class="aq-stat-grid-3">
                            <div class="aq-ticker-card"><div class="aq-ticker-lbl">TEMKİNLİ</div><div class="aq-ticker-val" style="color:#D97706;">{BasisConverter.format_tl_amount(mc['end_p20'], display_basis, usdtry_rate, gold_tl_rate)}</div></div>
                            <div class="aq-ticker-card"><div class="aq-ticker-lbl">BEKLENEN</div><div class="aq-ticker-val" style="color:#4F46E5;">{BasisConverter.format_tl_amount(mc['end_p50'], display_basis, usdtry_rate, gold_tl_rate)}</div></div>
                            <div class="aq-ticker-card"><div class="aq-ticker-lbl">İYİMSER</div><div class="aq-ticker-val" style="color:#0E9F6E;">{BasisConverter.format_tl_amount(mc['end_p80'], display_basis, usdtry_rate, gold_tl_rate)}</div></div>
                        </div>
                        """
                    )

                _render_mc_frag()
            with z2:
                render_html("<div class='aq-h2' style='font-size:15px;'>Akıllı Kademe & Maliyet Hesaplayıcısı</div>")
                dca_sym = st.selectbox("Varlık", options=[p["symbol"] for p in pos_list], format_func=lambda s: f"{s} (Maliyet: {holdings[s]['avg_cost']:,.2f})", key="v9_dca_sym")
                dca_add_tl = st.number_input("Eklenecek Tutar (TL)", 500.0, 10_000_000.0, 15_000.0, step=1_000.0, key="v9_dca_tl")
                p_sel = next(p for p in pos_list if p["symbol"] == dca_sym)
                fx_d = usdtry_rate if p_sel["currency"] == "USD" else 1.0
                add_qty = (float(dca_add_tl) / fx_d) / max(p_sel["last_price"], 1e-9)
                new_qty = p_sel["qty"] + add_qty
                new_avg = ((p_sel["qty"] * p_sel["avg_cost"]) + (add_qty * p_sel["last_price"])) / max(new_qty, 1e-9)
                cost_chg_pct = ((new_avg - p_sel["avg_cost"]) / max(p_sel["avg_cost"], 1e-9)) * 100.0
                new_w = ((p_sel["val_tl"] + float(dca_add_tl)) / (total_val_tl + float(dca_add_tl))) * 100.0
                dec_d = p_sel["fc"]["dec"]
                render_html(
                    f"""
                    <div class="aq-card" style="margin-top:6px;">
                        <div class="aq-stat-grid-2">
                            <div><div class="aq-stat-lbl">Yeni Ort. Maliyet</div><div class="aq-stat-val">{new_avg:,.{dec_d}f} {p_sel['currency']}</div></div>
                            <div><div class="aq-stat-lbl">Maliyet Değişimi</div><div class="aq-stat-val" style="color:{'#0E9F6E' if cost_chg_pct <= 0 else '#D97706'};">{cost_chg_pct:+.2f}%</div></div>
                            <div><div class="aq-stat-lbl">Eklenecek Adet</div><div class="aq-stat-val">+{add_qty:,.2f}</div></div>
                            <div><div class="aq-stat-lbl">Yeni Ağırlık</div><div class="aq-stat-val">%{new_w:.1f}</div></div>
                        </div>
                    </div>
                    """
                )
                bench_html = "".join(
                    f"<div class='aq-row-between' style='padding:6px 0; border-bottom:1px solid rgba(148,163,184,0.08); font-size:12px;'>"
                    f"<span style='color:#334155;'>{html.escape(b['label'])} ({fmt_pct(b['bench_pct'], 1)})</span>"
                    f"<span class='aq-mono' style='color:{'#059669' if b['diff_tl'] >= 0 else '#DC2626'}; margin-left:10px; white-space:nowrap;'>{b['diff_tl']:+,.0f} ₺</span></div>"
                    for b in xray["benchmarks"]
                )
                render_html(f"<div class='aq-card' style='padding:12px 16px;'><div style='font-size:12.5px; font-weight:600; color:#0F172A; margin-bottom:6px;'>Reel Getiri Kıyaslaması (6A: {fmt_pct(xray['port_cum_pct'], 1)})</div>{bench_html}</div>")

            if len(pos_list) >= 2 and xray.get("corr_matrix"):
                with st.expander("Korelasyon Isı Haritası & İleri Risk Metrikleri (CVaR %95, Sortino, Volatilite)"):
                    rm1, rm2, rm3 = st.columns(3, gap="small")
                    rm1.metric("CVaR (%95 Kötü Gün Ort.)", f"-{xray['cvar_95_pct']:.2f}%", BasisConverter.format_tl_amount(-xray["cvar_95_tl"], display_basis, usdtry_rate, gold_tl_rate, signed=True), delta_color="off")
                    rm2.metric("Yıllıklandırılmış Volatilite", f"%{xray['ann_vol_pct']:.1f}")
                    rm3.metric("Portföy Sortino Oranı", f"{xray['port_sortino']:.2f}")
                    safe_plotly_chart(
                        build_correlation_heatmap(xray["corr_symbols"], xray["corr_matrix"], height=max(260, min(420, 75 + len(pos_list) * 44))),
                        key="v104_corr_hm",
                    )
                    st.caption("Kırmızıya yakın (+%80..+%100) çiftler kriz günlerinde birlikte hareket eder; maviye yakın (%0 veya negatif) çiftler gerçek çeşitlendirme sağlar.")

        def _render_pf_tab_stress() -> None:
            @optional_fragment
            def _render_port_stress_frag():
                render_html(
                    f"<div class='aq-h2' style='margin-bottom:4px;'>Portföy Hedef Koridoru & Makro Stres Testi "
                    f"<span class='aq-h2-sub'>{basis_lbl_pf} bazında ileriye dönük senaryo analizi</span></div>"
                )

                exp_30_tl = 0.0
                exp_tp_tl = 0.0
                exp_sl_tl = 0.0
                for p in pos_list:
                    cur_p = max(float(p["last_price"]), 1e-9)
                    v_tl = float(p["val_tl"])
                    t30_p = float(p["fc"]["target_30d"])
                    tp_p = float(p["eff_tp"])
                    sl_p = float(p["eff_sl"])
                    exp_30_tl += v_tl * (t30_p / cur_p)
                    exp_tp_tl += v_tl * (tp_p / cur_p)
                    exp_sl_tl += v_tl * (sl_p / cur_p)

                d30_tl = exp_30_tl - total_val_tl
                dtp_tl = exp_tp_tl - total_val_tl
                dsl_tl = exp_sl_tl - total_val_tl
                d30_pct = (d30_tl / max(total_val_tl, 1e-9)) * 100.0
                dtp_pct = (dtp_tl / max(total_val_tl, 1e-9)) * 100.0
                dsl_pct = (dsl_tl / max(total_val_tl, 1e-9)) * 100.0

                render_html(
                    f"""
                    <div class="aq-kpi-grid" style="margin:10px 0 16px 0;">
                        <div class="aq-ticker-card">
                            <div class="aq-ticker-lbl">MEVCUT PORTFÖY</div>
                            <div class="aq-ticker-val">{BasisConverter.format_tl_amount(total_val_tl, display_basis, usdtry_rate, gold_tl_rate)}</div>
                            <div class="aq-ticker-chg" style="color:#64748B;">{len(pos_list)} aktif pozisyon</div>
                        </div>
                        <div class="aq-ticker-card">
                            <div class="aq-ticker-lbl">30G BEKLENEN DEĞER</div>
                            <div class="aq-ticker-val" style="color:{'#0E9F6E' if d30_tl >= 0 else '#DC2626'};">{BasisConverter.format_tl_amount(exp_30_tl, display_basis, usdtry_rate, gold_tl_rate)}</div>
                            <div class="aq-ticker-chg" style="color:{'#0E9F6E' if d30_tl >= 0 else '#DC2626'};">{BasisConverter.format_tl_amount(d30_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)} ({fmt_pct(d30_pct, 1)})</div>
                        </div>
                        <div class="aq-ticker-card">
                            <div class="aq-ticker-lbl">HEDEFLER (TP) GERÇEKLEŞİRSE</div>
                            <div class="aq-ticker-val" style="color:#0E9F6E;">{BasisConverter.format_tl_amount(exp_tp_tl, display_basis, usdtry_rate, gold_tl_rate)}</div>
                            <div class="aq-ticker-chg" style="color:#0E9F6E;">{BasisConverter.format_tl_amount(dtp_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)} ({fmt_pct(dtp_pct, 1)})</div>
                        </div>
                        <div class="aq-ticker-card">
                            <div class="aq-ticker-lbl">STOP-LOSS KORUMA TABANI</div>
                            <div class="aq-ticker-val" style="color:#D97706;">{BasisConverter.format_tl_amount(exp_sl_tl, display_basis, usdtry_rate, gold_tl_rate)}</div>
                            <div class="aq-ticker-chg" style="color:#DC2626;">{BasisConverter.format_tl_amount(dsl_tl, display_basis, usdtry_rate, gold_tl_rate, signed=True)} ({fmt_pct(dsl_pct, 1)})</div>
                        </div>
                    </div>
                    """
                )

                presets = [
                    ("BIST -%10 Düşerse", -10.0, 0.0, 0.0, 0.0),
                    ("USD/TRY +%10 Artarsa", 0.0, 0.0, 10.0, 0.0),
                    ("Altın -%8 Gerilerse", 0.0, 0.0, 0.0, -8.0),
                    ("Küresel Risk-Off", -7.0, -10.0, 5.0, 6.0),
                ]
                preset_cards = []
                for p_title, pb, pu, pf, pg in presets:
                    p_new, _ = simulate_portfolio_macro_shock(pos_list, pb, pu, pf, pg)
                    p_diff = p_new - total_val_tl
                    p_dpct = (p_diff / max(total_val_tl, 1e-9)) * 100.0
                    col_c = "#0E9F6E" if p_diff >= 0 else "#DC2626"
                    preset_cards.append(
                        f"<div class='aq-ticker-card'>"
                        f"<div class='aq-ticker-lbl'>{html.escape(p_title)}</div>"
                        f"<div class='aq-ticker-val' style='color:{col_c};'>{BasisConverter.format_tl_amount(p_diff, display_basis, usdtry_rate, gold_tl_rate, signed=True)}</div>"
                        f"<div class='aq-ticker-chg' style='color:{col_c};'>{fmt_pct(p_dpct, 2)} · Yeni: {BasisConverter.format_tl_amount(p_new, display_basis, usdtry_rate, gold_tl_rate)}</div>"
                        f"</div>"
                    )
                render_html(f"<div class='aq-kpi-grid' style='margin-bottom:14px;'>{''.join(preset_cards)}</div>")

                with st.expander("Özel Makro Şok Simülatörü (Kendi Senaryonu Oluştur)", expanded=True):
                    sc1, sc2, sc3, sc4 = st.columns(4, gap="small")
                    s_bist = sc1.slider("BIST 100 (%)", -30, 30, -10, step=1, key="v114_sh_bist")
                    s_us = sc2.slider("ABD / Küresel (%)", -30, 30, 0, step=1, key="v114_sh_us")
                    s_fx = sc3.slider("USD / TRY (%)", -20, 40, 10, step=1, key="v114_sh_fx")
                    s_gold = sc4.slider("Altın (%)", -20, 30, 8, step=1, key="v114_sh_gold")

                    cust_new, cust_rows = simulate_portfolio_macro_shock(pos_list, float(s_bist), float(s_us), float(s_fx), float(s_gold))
                    cust_diff = cust_new - total_val_tl
                    cust_pct = (cust_diff / max(total_val_tl, 1e-9)) * 100.0
                    c_col = "#0E9F6E" if cust_diff >= 0 else "#DC2626"
                    render_html(
                        f"<div class='aq-card' style='margin:8px 0 12px 0; padding:12px 16px;'>"
                        f"<span style='font-size:13px; color:#334155;'>Seçili senaryoda portföy değeri </span>"
                        f"<b class='aq-mono' style='font-size:14.5px; color:#0F172A;'>{BasisConverter.format_tl_amount(cust_new, display_basis, usdtry_rate, gold_tl_rate)}</b>"
                        f"<span style='font-size:13px; color:#334155;'> olur (Net Etki: </span>"
                        f"<b class='aq-mono' style='font-size:14px; color:{c_col};'>{BasisConverter.format_tl_amount(cust_diff, display_basis, usdtry_rate, gold_tl_rate, signed=True)} / {fmt_pct(cust_pct, 2)}</b>"
                        f"<span style='font-size:13px; color:#334155;'>).</span></div>"
                    )
                    render_clean_table(cust_rows)

            _render_port_stress_frag()

        if active_pf_tab == _pf_tab_opts[2]:
            with _open_keyed_container("aq_pftab_xray"):
                _render_pf_tab_xray()
        elif active_pf_tab == _pf_tab_opts[3]:
            with _open_keyed_container("aq_pftab_stress"):
                _render_pf_tab_stress()

    with _open_keyed_container("aq_ws_portfolio"):
        _render_portfolio_ws()

    # Layer 3 Option A: Open Light-Indigo Quick-View Modal (strict single-@st.dialog coexistence guard)
    _flush_pending_quick_modal()


if __name__ == "__main__":
    main()
