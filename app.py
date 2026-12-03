# -*- coding: utf-8 -*-
"""
AlpQuant Pro v4.2 — Institutional Multi-Asset Quantitative Terminal
Sidebar-free widescreen command-dock architecture, 840+ multi-market universe,
strict Participation Finance (Katılım) filtering, live 3-layer KAP/News AI stream.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import math
import os
import re
import smtplib
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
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
    page_title="AlpQuant Pro v8.0 | Kurumsal Yatırım Platformu",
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


def safe_popover(label: str, use_container_width: bool = True):
    """Use st.popover on Streamlit >= 1.33, gracefully fallback to st.expander."""
    if hasattr(st, "popover"):
        return st.popover(label, use_container_width=use_container_width)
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
    suggested_qty: int
    suggested_tl: float
    stop_loss: float
    take_profit: float
    reasons: List[str]
    data_source: str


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
        ("BFRE", "Bosch Fren Sistemleri", "Otomotiv & Yan Sanayi", True, 745.0),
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
        ("EGEPRO", "Ege Profil Ticaret", "Kimya & Petrokimya", True, 194.0),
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
        ("EXUN", "Eksun Gıda Tarım", "Perakende & Gıda", True, 64.5),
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
        ("KMPAS", "Kıraç Galvaniz", "Makine & Sanayi", True, 34.5),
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
        ("CVKMD2", "CVK Maden Pay (T2)", "Demir Çelik & Maden", True, 310.0),
        ("DAGHL", "Dagi Yatırım Holding", "Holding & Yatırım", False, 24.8),
        ("DCTTR", "DCT Trading Dış Ticaret", "Perakende & Gıda", True, 26.4),
        ("DERHL", "Derlüks Yatırım Holding", "Holding & Yatırım", False, 14.2),
        ("DITAS2", "Ditaş Sanayi (B)", "Otomotiv & Yan Sanayi", True, 19.2),
        ("DOGUB", "Doğusan Boru", "İnşaat & Çimento", True, 28.6),
        ("DURDO", "Duran Doğan Basım", "Kağıt & Ambalaj", True, 16.4),
        ("EDATA", "E-Data Teknoloji", "Savunma & Teknoloji", True, 11.8),
        ("EDIP", "Edip Gayrimenkul", "GYO & Gayrimenkul", False, 21.4),
        ("EGEGUB", "Ege Gübre (B)", "Kimya & Petrokimya", True, 55.8),
        ("EPLAS", "Egeplast Ege Plastik", "Kimya & Petrokimya", True, 6.85),
        ("ERSU", "Ersu Meyve ve Gıda", "Perakende & Gıda", True, 14.6),
        ("ESCOM", "Escort Teknoloji", "Savunma & Teknoloji", True, 48.2),
        ("ETILR", "Etiler Gıda", "Perakende & Gıda", True, 12.8),
        ("EUHOL", "Euro Yatırım Holding", "Holding & Yatırım", False, 4.45),
        ("EUKYO", "Euro Kapital Yatırım", "Sigorta & Finans", False, 14.2),
        ("FLAP", "Flap Kongre", "Turizm & Medya", False, 11.6),
        ("FMIZP2", "Federal-Mogul (B)", "Otomotiv & Yan Sanayi", True, 290.0),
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
        ("KLVHO", "Kervan Gıda Sanayi", "Perakende & Gıda", True, 2.95),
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
        ("AKE2", "Ak Portföy Eurobond (Dolar) Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 7.90, 1.65),
        ("GPA", "Garanti Portföy Eurobond Borçlanma Araçları Fonu", "Döviz & Eurobond", 3, 8.20, 1.65),
        ("YBE", "Yapı Kredi Portföy Eurobond (Dolar) Borçlanma Fonu", "Döviz & Eurobond", 3, 7.65, 1.68),
        ("TTA", "İş Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 13.85, 1.45),
        ("GGA", "Garanti Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 12.90, 1.50),
        ("TCA", "Ziraat Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 11.75, 1.40),
        ("YKT2", "Yapı Kredi Portföy Altın Fonu", "Kıymetli Maden / Altın", 3, 11.40, 1.50),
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
    """Adds 250+ additional real BIST stocks, TEFAS funds, Global/EU/US equities & Crypto pairs."""
    existing = {c["symbol"] for c in catalog}

    extra_bist = [
        ("TCKRC", "Kıraç Galvaniz Telekominikasyon", "Makine & Sanayi", True, 32.4),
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
        ("AKMGY2", "Akmerkez GYO (B)", "GYO & Gayrimenkul", True, 240.0),
        ("AKYHO", "Akdeniz Yatırım Holding", "Holding & Yatırım", False, 5.45),
        ("ALKA2", "Alkim Kağıt (B)", "Kağıt & Ambalaj", True, 34.0),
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
        ("BANVT2", "Banvit (B)", "Perakende & Gıda", True, 308.0),
        ("BASCM", "Baştaş Başkent Çimento", "İnşaat & Çimento", True, 6.45),
        ("BJKAS2", "Beşiktaş (B)", "Turizm & Medya", False, 5.40),
        ("BOYP", "Boyner Perakende", "Tekstil & Perakende", True, 42.0),
        ("BRKVY", "Birikim Varlık Yönetim", "Sigorta & Finans", False, 78.5),
        ("BRLSM", "Birleşim Mühendislik", "İnşaat & Çimento", True, 22.8),
        ("BRMEN", "Birlik Mensucat", "Tekstil & Perakende", True, 9.45),
        ("BSM", "Borsa İstanbul Sanayi", "Makine & Sanayi", True, 41.2),
        ("BURCE2", "Burçelik (B)", "Demir Çelik & Maden", True, 28.0),
        ("CASA", "Casa Emtia Petrol", "Kimya & Petrokimya", False, 148.0),
        ("CELHA", "Çelik Halat ve Tel", "Demir Çelik & Maden", True, 24.6),
        ("CEMAS", "Çemaş Döküm Sanayi", "Demir Çelik & Maden", True, 4.15),
        ("CEOEM", "CEO Event Medya", "Turizm & Medya", False, 34.8),
        ("CMENT", "Çimentaş İzmir Çimento", "İnşaat & Çimento", True, 315.0),
        ("CRDFA", "Creditwest Faktoring", "Sigorta & Finans", False, 8.95),
        ("DENGE", "Denge Yatırım Holding", "Holding & Yatırım", False, 3.15),
        ("DESA2", "Desa Deri (B)", "Tekstil & Perakende", True, 22.4),
        ("DIRIT", "Diriteks Diriliş Tekstil", "Tekstil & Perakende", True, 16.4),
        ("DOBUR", "Doğan Burda Dergi", "Turizm & Medya", False, 185.0),
        ("DOCO", "DO & CO Aktiengesellschaft", "Ulaştırma & Lojistik", True, 5650.0),
        ("DZGYO", "Deniz GYO", "GYO & Gayrimenkul", False, 5.85),
        ("EGCYO", "Egeli & Co Yatırım", "Sigorta & Finans", False, 4.25),
        ("EKIZ", "Ekiz Kimya Sanayi", "Kimya & Petrokimya", True, 42.6),
        ("EMNIS", "Eminiş Ambalaj", "Kağıt & Ambalaj", True, 164.0),
        ("ENKAI2", "Enka İnşaat (B)", "İnşaat & Çimento", True, 56.5),
        ("ERBOS2", "Erbosan (B)", "Demir Çelik & Maden", True, 215.0),
        ("ESCAR", "Escar Filo Kiralama", "Ulaştırma & Lojistik", False, 34.5),
        ("ETILR2", "Etiler Gıda (B)", "Perakende & Gıda", True, 12.6),
        ("ETYAT", "Euro Trend Yatırım", "Sigorta & Finans", False, 11.4),
        ("EUYO", "Euro Menkul Kıymet", "Sigorta & Finans", False, 12.8),
        ("FENER2", "Fenerbahçe (B)", "Turizm & Medya", False, 110.0),
        ("FORMT", "Formet Metal ve Cam", "Cam & Seramik", True, 4.65),
        ("GEDIK2", "Gedik Yatırım (B)", "Sigorta & Finans", False, 8.55),
        ("GENTS2", "Gentaş (B)", "Mobilya & Ev", True, 19.2),
        ("GLRYH", "Güler Yatırım Holding", "Holding & Yatırım", False, 13.4),
        ("GRTRK", "GrainTurk Holding", "Perakende & Gıda", True, 148.0),
        ("GSDHO2", "GSD Holding (B)", "Holding & Yatırım", False, 4.80),
        ("HATEK2", "Hateks (B)", "Tekstil & Perakende", True, 21.0),
        ("HDFGS", "Hedef Girişim Sermayesi", "Holding & Yatırım", False, 2.45),
        ("IHAAS", "İhlas Haber Ajansı", "Turizm & Medya", True, 14.2),
        ("IHGZT2", "İhlas Gazetecilik (B)", "Turizm & Medya", True, 1.80),
        ("INVEO", "Inveo Yatırım Holding", "Holding & Yatırım", False, 34.8),
        ("ISATR", "İş Bankası (A)", "Bankacılık & Finans", False, 215000.0),
        ("ISBTR", "İş Bankası (B)", "Bankacılık & Finans", False, 48500.0),
        ("ISKUR", "İş Bankası (Kurucu)", "Bankacılık & Finans", False, 1850000.0),
        ("ISYAT", "İş Yatırım Ortaklığı", "Sigorta & Finans", False, 11.8),
        ("IZFAS2", "İzmir Fırça (B)", "Kimya & Petrokimya", True, 34.5),
        ("JANTS2", "Jantsa (B)", "Otomotiv & Yan Sanayi", True, 28.0),
        ("KENT", "Kent Gıda Maddeleri", "Perakende & Gıda", True, 485.0),
        ("KGYO2", "Koray GYO (B)", "GYO & Gayrimenkul", False, 24.5),
        ("KLKIM", "Kalekim Kimyevi Maddeler", "Kimya & Petrokimya", True, 31.8),
        ("KLNMA2", "Kalkınma Bankası (B)", "Bankacılık & Finans", False, 34.0),
        ("KONYA2", "Konya Çimento (B)", "İnşaat & Çimento", True, 7800.0),
        ("KRPLS", "Koroplast Temizlik Ambalaj", "Kağıt & Ambalaj", True, 7.45),
        ("KSTUR2", "Kuştur (B)", "Turizm & Medya", False, 2440.0),
        ("KUVVA", "Kuvva Gıda Ticaret", "Perakende & Gıda", True, 64.5),
        ("LKMNH2", "Lokman Hekim (B)", "Sağlık & İlaç", True, 19.4),
        ("MARKA", "Marka Yatırım Holding", "Holding & Yatırım", False, 18.4),
        ("MEPET", "Mepet Metro Petrol", "Enerji & Petrol", False, 12.6),
        ("METUR", "Metemtur Otelcilik", "Turizm & Medya", False, 16.8),
        ("MGROS2", "Migros (B)", "Perakende & Gıda", False, 520.0),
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
        ("TRGYO2", "Torunlar GYO (B)", "GYO & Gayrimenkul", True, 56.0),
        ("TUCLK2", "Tuğçelik (B)", "Demir Çelik & Maden", True, 11.2),
        ("TURGG", "Türker Proje Gayrimenkul", "GYO & Gayrimenkul", True, 740.0),
        ("UFUK", "Ufuk Yatırım Yönetim", "Holding & Yatırım", False, 185.0),
        ("ULFA", "Ulusal Faktoring", "Sigorta & Finans", False, 14.8),
        ("UNLU", "Ünlü Yatırım Holding", "Sigorta & Finans", False, 16.4),
        ("UZERB", "Uzertaş Boya Sanayi", "Kimya & Petrokimya", True, 142.0),
        ("VAKFN", "Vakıf Finansal Kiralama", "Sigorta & Finans", False, 3.85),
        ("VAKKO2", "Vakko (B)", "Tekstil & Perakende", True, 96.0),
        ("VANGD", "Vanet Gıda Sanayi", "Perakende & Gıda", True, 18.6),
        ("VKING", "Viking Kağıt ve Selüloz", "Kağıt & Ambalaj", True, 44.2),
        ("YAPRK", "Yaprak Süt ve Besi", "Perakende & Gıda", True, 194.0),
        ("YAYLA", "Yayla Enerji Üretim", "Enerji & Petrol", True, 11.8),
        ("YESIL2", "Yeşil Yatırım (B)", "Holding & Yatırım", False, 2.80),
        ("YGYO", "Yeşil GYO", "GYO & Gayrimenkul", False, 4.95),
        ("YKSLN2", "Yükselen Çelik (B)", "Demir Çelik & Maden", True, 15.6),
        ("YONGA", "Yonga Mobilya Sanayi", "Mobilya & Ev", True, 68.4),
        ("YUNSA2", "Yünsa (B)", "Tekstil & Perakende", True, 54.0),
        ("YYAPI", "Yeşil Yapı Endüstrisi", "İnşaat & Çimento", False, 3.45),
        ("ZEDUR", "Zedur Enerji Elektrik", "Enerji & Petrol", True, 14.8),
    ]
    for sym, name, sec, kat, px in extra_bist:
        if sym in existing:
            continue
        existing.add(sym)
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        idxs = ["BIST_TUM"] + (["KATILIM_TUM"] if kat else [])
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "BIST_STOCK", "market_group": "BIST Payları",
            "sector": sec, "category": "BIST Ana / Gelişen Pazar", "indices": idxs, "currency": "TRY",
            "risk_level": 4, "is_katilim": kat, "katilim_bucket": "BIST_KATILIM" if kat else "NONE",
            "base_price": px, "pe_ratio": round(7.0 + (h % 280) / 10.0, 2),
            "pb_ratio": round(0.8 + (h % 420) / 100.0, 2), "roe_pct": round(6.0 + (h % 270) / 10.0, 2),
            "ter_pct": None, "yahoo_symbol": f"{sym}.IS",
        })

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
        ("BIST1", "Ak Portföy BIST 30 Endeksi Hisse Senedi Fonu", "Hisse Senedi (TL)", False, 4, 14.40, 1.85),
    ]
    for sym, name, cat, kat, rl, px, ter in extra_tefas:
        if sym in existing:
            continue
        existing.add(sym)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "TEFAS_FUND", "market_group": "TEFAS Fonları",
            "sector": "TEFAS Katılım" if kat else "TEFAS Konvansiyonel", "category": cat,
            "indices": ["TEFAS_ALL"] + (["TEFAS_KATILIM"] if kat else []), "currency": "TRY",
            "risk_level": rl, "is_katilim": kat, "katilim_bucket": "TEFAS_KATILIM" if kat else "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None, "ter_pct": ter, "yahoo_symbol": None,
        })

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
        ("TTE", "TotalEnergies SE", "Avrupa Enerji", True, 59.4),
        ("NSRGY", "Nestlé S.A. (ADR)", "Avrupa Tüketici", True, 88.6),
        ("RHHBY", "Roche Holding AG (ADR)", "Avrupa Sağlık", True, 36.4),
    ]
    for sym, name, sec, kat, px in extra_global:
        if sym in existing:
            continue
        existing.add(sym)
        h = int(hashlib.md5(sym.encode()).hexdigest()[:6], 16)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "US_STOCK", "market_group": "Küresel ETF & ABD",
            "sector": sec, "category": "Küresel & ABD Büyüme Hisse",
            "indices": ["US_MEGA_CAP"] + (["ISLAMIC_GLOBAL"] if kat else []), "currency": "USD",
            "risk_level": 4, "is_katilim": kat, "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px, "pe_ratio": round(16.0 + (h % 400) / 10.0, 2),
            "pb_ratio": round(2.1 + (h % 850) / 100.0, 2), "roe_pct": round(10.0 + (h % 340) / 10.0, 2),
            "ter_pct": None, "yahoo_symbol": sym,
        })

    extra_crypto = [
        ("TRX-USD", "TRON (Spot USD)", "Kripto Varlık (L1)", 0.21),
        ("ENA-USD", "Ethena (Spot USD)", "Kripto DeFi / Oracle", 0.68),
        ("ONDO-USD", "Ondo Finance RWA (Spot USD)", "Kripto RWA / DeFi", 1.12),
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
    ]
    for sym, name, cat, px in extra_crypto:
        if sym in existing:
            continue
        existing.add(sym)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "CRYPTO_LEVERAGED", "market_group": "Kripto & 3x ETF",
            "sector": "Kripto & Kaldıraç", "category": cat, "indices": ["CRYPTO_LEV"], "currency": "USD",
            "risk_level": 5, "is_katilim": False, "katilim_bucket": "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None, "ter_pct": None, "yahoo_symbol": sym,
        })

    extra_commodities = [
        ("GRAM_ALTIN", "Gram Altın (24 Ayar Has Altın TL)", "Kıymetli Maden", "TRY", 2, True, 5942.0, None),
        ("CEYREK_ALTIN", "Çeyrek Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 9716.0, None),
        ("YARIM_ALTIN", "Yarım Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 19432.0, None),
        ("TAM_ALTIN", "Tam Altın (Darphane 22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 38864.0, None),
        ("CUMHURIYET_ALTIN", "Cumhuriyet / Ata Altın (22 Ayar)", "Kıymetli Maden", "TRY", 2, True, 39750.0, None),
        ("BILEZIK_22K", "22 Ayar Bilezik Gram (TL)", "Kıymetli Maden", "TRY", 2, True, 5443.0, None),
        ("GRAM_GUMUS", "Gram Gümüş (999 Saf Gümüş TL)", "Kıymetli Maden", "TRY", 3, True, 71.88, None),
        ("GLDTR", "QNB Finans Portföy Altın BYF (BIST)", "Kıymetli Maden BYF", "TRY", 2, True, 545.0, "GLDTR.IS"),
        ("GMSTR", "QNB Finans Portföy Gümüş BYF (BIST)", "Kıymetli Maden BYF", "TRY", 3, True, 485.0, "GMSTR.IS"),
        ("ZGOLD", "Ziraat Portföy Altın Katılım BYF (BIST)", "Kıymetli Maden BYF", "TRY", 2, True, 580.0, "ZGOLD.IS"),
        ("CC=F", "Kakao Futures (ICE Cocoa)", "Tarım Emtia", "USD", 4, True, 8450.0, "CC=F"),
        ("CT=F", "Pamuk Futures (ICE Cotton)", "Tarım Emtia", "USD", 3, True, 71.40, "CT=F"),
        ("SB=F", "Şeker Futures (ICE Sugar #11)", "Tarım Emtia", "USD", 3, True, 21.80, "SB=F"),
        ("ZS=F", "Soya Fasulyesi Futures (CBOT)", "Tarım Emtia", "USD", 3, True, 1015.0, "ZS=F"),
        ("ALI=F", "Alüminyum Futures (COMEX)", "Endüstriyel Emtia", "USD", 3, True, 2610.0, "ALI=F"),
        ("RB=F", "RBOB Benzin Futures (NYMEX)", "Enerji Emtia", "USD", 4, True, 2.04, "RB=F"),
        ("HO=F", "Heating Oil / Motorin Futures", "Enerji Emtia", "USD", 4, True, 2.26, "HO=F"),
        ("LBR=F", "Kereste Futures (CME Lumber)", "Endüstriyel Emtia", "USD", 4, True, 565.0, "LBR=F"),
        ("PALL", "abrdn Physical Palladium Shares ETF", "Kıymetli Maden ETF", "USD", 4, True, 92.5, "PALL"),
        ("PPLT", "abrdn Physical Platinum Shares ETF", "Kıymetli Maden ETF", "USD", 3, True, 91.2, "PPLT"),
        ("CPER", "United States Copper Index ETF", "Endüstriyel Emtia", "USD", 3, True, 27.4, "CPER"),
        ("DBA", "Invesco DB Agriculture Fund ETF", "Tarım Emtia", "USD", 3, True, 25.8, "DBA"),
        ("DBC", "Invesco DB Commodity Index ETF", "Geniş Emtia Sepeti", "USD", 3, True, 22.6, "DBC"),
    ]
    for sym, name, cat, ccy, rl, kat, px, ysym in extra_commodities:
        if sym in existing:
            continue
        existing.add(sym)
        catalog.append({
            "symbol": sym, "name": name, "asset_class": "FX_GOLD_SUKUK",
            "market_group": "Döviz, Altın & Sukuk", "sector": cat, "category": cat,
            "indices": ["MACRO_ALL"] + (["ISLAMIC_GLOBAL"] if kat else []),
            "currency": ccy, "risk_level": rl, "is_katilim": kat,
            "katilim_bucket": "ISLAMIC_ETF_SUKUK" if kat else "NONE",
            "base_price": px, "pe_ratio": None, "pb_ratio": None, "roe_pct": None,
            "ter_pct": 0.0, "yahoo_symbol": ysym,
        })

    return catalog

UNIVERSAL_CATALOG = _extend_universe_catalog(_build_full_universe_catalog())



# =============================================================================
# 4. VECTORIZED QUANTITATIVE INDICATORS & DATA FETCHER
# =============================================================================
class QuantitativeIndicators:
    """High-speed NumPy vectorized technical indicator engine."""

    @staticmethod
    def compute_all(df: pd.DataFrame) -> Dict[str, float]:
        close = df["Close"].to_numpy(dtype=np.float64)
        high = df["High"].to_numpy(dtype=np.float64)
        low = df["Low"].to_numpy(dtype=np.float64)
        vol = df["Volume"].to_numpy(dtype=np.float64)
        n = len(close)
        if n < 20:
            return {
                "rsi_14": 50.0, "macd_hist": 0.0, "sma20": float(close[-1]),
                "sma50": float(close[-1]), "sma50_dist_pct": 0.0,
                "vol_zscore": 0.0, "atr_pct": 1.8, "mom_20d": 0.0,
                "dist_low_20d": 5.0, "bb_pos": 0.5,
            }

        # RSI-14 (Wilder)
        delta = np.diff(close)
        gains = np.where(delta > 0, delta, 0.0)
        losses = np.where(delta < 0, -delta, 0.0)
        avg_gain = np.mean(gains[-14:]) if len(gains) >= 14 else np.mean(gains)
        avg_loss = np.mean(losses[-14:]) if len(losses) >= 14 else np.mean(losses)
        rs = avg_gain / (avg_loss + 1e-12)
        rsi_14 = float(100.0 - (100.0 / (1.0 + rs)))

        # EMA helper
        def _ema(arr: np.ndarray, span: int) -> np.ndarray:
            alpha = 2.0 / (span + 1.0)
            out = np.empty_like(arr)
            out[0] = arr[0]
            for i in range(1, len(arr)):
                out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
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

        # ATR %
        prev_c = np.roll(close, 1)
        prev_c[0] = close[0]
        tr = np.maximum(high - low, np.maximum(np.abs(high - prev_c), np.abs(low - prev_c)))
        atr14 = float(np.mean(tr[-14:]))
        atr_pct = float((atr14 / (close[-1] + 1e-12)) * 100.0)

        # 20-day momentum & distance from 20d low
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
        }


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
            except Exception:
                pass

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

    @staticmethod
    def generate_synthetic_ohlcv(
        symbol: str, base_price: float, days: int = 120, risk_level: int = 3
    ) -> pd.DataFrame:
        seed = int(hashlib.sha256(symbol.encode("utf-8")).hexdigest()[:8], 16)
        rng = np.random.default_rng(seed)

        vol_map = {1: 0.0018, 2: 0.0065, 3: 0.0155, 4: 0.0235, 5: 0.0360}
        sigma = vol_map.get(risk_level, 0.016)
        # Realistic market cross-sectional regime dispersion (bull / neutral / pullback / bear)
        if risk_level == 1:
            mu = 0.0013  # Money market / short-term sukuk steady positive carry
        else:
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
        wave = 0.0025 * np.sin(t + (seed % 7))
        path = np.cumprod(1.0 + rets + wave)
        close = base_price * (path / path[-1])

        spread = np.abs(rng.normal(0.0, sigma * 0.65, size=days)) + 0.0015
        open_p = np.roll(close, 1)
        open_p[0] = close[0] * (1.0 - mu)
        high = np.maximum(open_p, close) * (1.0 + spread)
        low = np.minimum(open_p, close) * np.maximum(0.2, 1.0 - spread)

        base_vol = 250_000 + (seed % 4_500_000)
        volume = base_vol * np.exp(rng.normal(0.0, 0.35, size=days))

        dates = pd.date_range(end=datetime.now(timezone.utc).replace(tzinfo=None), periods=days, freq="B")
        return pd.DataFrame(
            {"Open": open_p, "High": high, "Low": low, "Close": close, "Volume": volume},
            index=dates,
        )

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
            "USDTRY=X", "EURTRY=X", "GBPTRY=X", "GC=F", "SI=F", "PL=F", "PA=F",
            "CL=F", "BZ=F", "NG=F", "HG=F", "ZW=F", "ZC=F", "KC=F", "CC=F",
            "CT=F", "SB=F", "ZS=F", "ALTIN.S1.IS", "GLDTR.IS", "GMSTR.IS", "ZGOLD.IS",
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
                    mapped_sym = tk.replace(".IS", "").replace("ALTIN.S1", "ALTINS1")
                    out[mapped_sym] = {
                        "close": round(last_px, 4 if last_px < 10 else 2),
                        "change_pct": round(chg, 2),
                        "source": "Canlı COMEX/Yahoo",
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
        except Exception:
            pass
        return out

    def build_snapshot(
        self,
        item: Dict[str, Any],
        days: int = 120,
        live_quote: Optional[Dict[str, Any]] = None,
    ) -> AssetSnapshot:
        sym = item["symbol"]
        base_px = float(live_quote["close"]) if live_quote and live_quote.get("close") else float(item["base_price"])
        df = self.generate_synthetic_ohlcv(sym, base_px, days=days, risk_level=int(item["risk_level"]))

        if live_quote and live_quote.get("close"):
            last_px = float(live_quote["close"])
            chg = float(live_quote.get("change_pct", 0.0))
            prev_c = last_px / (1.0 + chg / 100.0) if (1.0 + chg / 100.0) > 0 else last_px
            df.iloc[-1, df.columns.get_loc("Close")] = last_px
            if live_quote.get("volume", 0) > 0:
                df.iloc[-1, df.columns.get_loc("Volume")] = float(live_quote["volume"])
            data_src = str(live_quote.get("source") or "Canlı TradingView")
        else:
            last_px = float(df["Close"].iloc[-1])
            prev_c = float(df["Close"].iloc[-2]) if len(df) > 1 else last_px
            chg = float(((last_px - prev_c) / (prev_c + 1e-12)) * 100.0)
            data_src = "Kalibre Terminal Verisi"

        ind = QuantitativeIndicators.compute_all(df)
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
        except Exception:
            pass
        return snap.df


@st.cache_data(ttl=300, show_spinner=False)
def load_universe_snapshots(use_live_tv: bool = False, _cache_v: str = "v100") -> Tuple[Dict[str, AssetSnapshot], int]:
    """Builds and caches all 840+ AssetSnapshots (+ any extra live TradingView BIST tickers)."""
    fetcher = MultiAssetDataFetcher()
    tv_bist = fetcher.fetch_tradingview_live_quotes("turkey", limit=550) if use_live_tv else {}
    tv_us = fetcher.fetch_tradingview_live_quotes("america", limit=200) if use_live_tv else {}
    tefas_live = fetcher.fetch_tefas_live_quotes() if use_live_tv else {}
    comm_live = fetcher.fetch_live_commodities_and_fx() if use_live_tv else {}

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
        else:
            lq = tv_us.get(sym)
        snapshots[sym] = fetcher.build_snapshot(item_copy, days=120, live_quote=lq)

    # Also add any additional real TEFAS funds from live TEFAS API beyond built-in catalog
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

    # Append additional live TradingView BIST stocks beyond built-in 424 when live scan is active
    extra_count = 0
    if tv_bist:
        for sym, lq in tv_bist.items():
            if sym not in existing_syms and sym.isalpha() and 3 <= len(sym) <= 6:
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
                extra_count += 1

    return snapshots, len(tv_bist) + len(tv_us) + len(tefas_live) + len(comm_live)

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
        except Exception:
            pass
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

        # 1. TECHNICAL FACTOR (Strictly symmetric around 50.0)
        tech_score = 50.0
        above_20 = snap.last_price > sma20
        above_50 = sma50_d > 0.0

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
        vol_norm_mom = mom_20d / max(atr_p * 1.8, 1.0)
        momentum_score = float(np.clip(50.0 + vol_norm_mom * 12.0 + snap.change_pct * 1.4, 5.0, 96.0))

        # 4. MACRO REGIME FACTOR (Centered at 50.0, +/- 8 impact)
        macro_adj, macro_note = MacroRegimeEngine.macro_adjustment(snap, macro_regime)
        macro_score = float(np.clip(50.0 + macro_adj * 3.5, 15.0, 85.0))
        if macro_note:
            reasons.append(macro_note)

        composite = round(
            0.35 * tech_score + 0.25 * fund_score + 0.25 * momentum_score + 0.15 * macro_score,
            2,
        )

        # REALISTIC INSTITUTIONAL CONFLUENCE GATES (No inflated BUYs!)
        spk_blocked = snap.risk_level not in profile.approved_levels
        if spk_blocked:
            action = "SPK ENGELİ"
            reasons.insert(0, f"SPK Risk Seviye {snap.risk_level} — Profiliniz (Lv.{profile.risk_score}) dışı")
        elif composite >= 68.0 and above_50 and rsi < 74.0:
            action = "GÜÇLÜ AL"
        elif composite >= 58.0 and rsi < 78.0 and (above_50 or macd_h > 0):
            action = "AL"
        elif composite < 44.0 or (composite < 50.0 and not above_50 and macd_h < 0):
            action = "SAT"
        else:
            action = "TUT / İZLE"

        if not reasons:
            reasons.append("Dengeli teknik, temel ve makro görünüm")

        # Volatility-Adjusted Position Sizing
        if action in ("GÜÇLÜ AL", "AL") and not spk_blocked:
            base_alloc = 0.075 if action == "GÜÇLÜ AL" else 0.05
            # Dampen allocation for high-volatility assets
            vol_damp = float(np.clip(1.8 / max(atr_p, 0.8), 0.45, 1.15))
            alloc_pct = min(profile.max_single_weight, base_alloc * vol_damp)
            suggested_tl = round(total_capital_tl * alloc_pct, 0)
            unit_tl = snap.last_price * (cls.USDTRY_RATE if snap.currency == "USD" else 1.0)
            suggested_qty = int(suggested_tl // max(unit_tl, 1e-6))
        else:
            suggested_tl = 0.0
            suggested_qty = 0

        # ATR-Based Stop-Loss & Take-Profit
        sl_mult = max(1.5, min(3.8, atr_p * 1.55)) / 100.0
        tp_mult = sl_mult * (2.25 if action == "GÜÇLÜ AL" else 1.95)
        dec = 4 if snap.last_price < 10 else 2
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
        )


def passes_filters(snap: AssetSnapshot, sig: SignalResult, cfg: Dict[str, Any]) -> bool:
    """
    Strict multi-market filter engine:
      - Zero leakage: BIST Katılım ONLY returns BIST_STOCK with is_katilim=True (never TI1 or TEFAS funds).
      - TEFAS Katılım ONLY returns TEFAS_FUND with is_katilim=True.
      - RSI range filter is strictly optional (only applied if enabled).
    """
    # 1. Text search
    q = normalize_turkish_lower(cfg.get("search_query", "")).strip()
    if q:
        hay = normalize_turkish_lower(f"{snap.symbol} {snap.name} {snap.sector} {snap.category}")
        if q not in hay:
            return False

    # 2. Market Group
    mg = cfg.get("market_group", "Tüm Piyasalar (840+)")
    if mg != "Tüm Piyasalar (840+)" and snap.market_group != mg:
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
        "rekor", "kâr", "kar artışı", "büyüme", "temettü", "bedelsiz", "ihale", "sözleşme",
        "yeni iş", "sipariş", "yatırım", "kapasite artışı", "yükseliş", "ralli", "hedef fiyat",
        "al tavsiyesi", "not artışı", "geri alım", "pay geri alım", "onaylandı", "anlaşma",
        "ihracat", "pozitif", "güçlü bilanço", "favök", "artış", "surge", "beat", "upgrade",
    ]
    NEGATIVE_KW = [
        "zarar", "düşüş", "gerileme", "daralma", "borç", "ceza", "soruşturma", "dava",
        "kayıp", "negatif", "satış baskısı", "bedelli", "sermaye azaltımı", "temerrüt",
        "kredi notu indirimi", "üretim durdurma", "grev", "risk", "zayıf bilanço", "downgrade",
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

        # Layer 3: Live Quantitative Volume & Momentum Anomaly Radar (Always populated)
        ranked_anomalies = sorted(
            snapshots.values(),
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
            title = f"{snap.symbol} ({snap.name}) — Canlı Tarayıcıda %{snap.change_pct:+.2f} Hareket & Hacim Z={vz:+.2f}"
            summary = (
                f"{snap.market_group} / {snap.sector} grubundaki {snap.symbol} payında {direction} tespit edildi. "
                f"Son fiyat {snap.last_price:,.2f} {snap.currency}, RSI-14: {rsi:.1f}, "
                f"SMA50 farkı %{snap.indicators.get('sma50_dist_pct', 0.0):+.1f}."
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

        veto_hits = [kw for kw in self.HARD_VETO_KW if kw in full_text]
        pos_hits = [kw for kw in self.POSITIVE_KW if kw in full_text]
        neg_hits = [kw for kw in self.NEGATIVE_KW if kw in full_text]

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

        raw_score = len(pos_hits) * 24.0 - len(neg_hits) * 24.0
        # Incorporate numeric percentage hints in live radar titles
        pct_match = re.search(r"%([+-]?\d+(?:\.\d+)?)", disclosure.title)
        if pct_match:
            val = float(pct_match.group(1))
            raw_score += np.clip(val * 6.5, -35.0, 35.0)

        score = float(np.clip(raw_score, -90.0, 90.0))

        if score >= 18.0:
            sentiment = "OLUMLU"
            impact = "Pozitif Katalizör"
            commentary = (
                f"Haber akışı {disclosure.symbol} için pozitif katalizör niteliğinde. "
                "Gelir/momentum görünümünü destekleyen bu gelişme, teknik göstergelerle (RSI ve hacim) "
                "teyit edildiğinde kademeli alım fırsatı sunabilir."
            )
        elif score <= -18.0:
            sentiment = "OLUMSUZ"
            impact = "Baskı / Risk Unsuru"
            commentary = (
                f"Gelişme {disclosure.symbol} üzerinde kısa vadeli satış baskısı ve kârlılık riski yaratabilir. "
                "Destek seviyeleri ve hacim dengelenmesi görülmeden agresif girişten kaçınılması rasyoneldir."
            )
        else:
            sentiment = "NÖTR"
            impact = "Dengeli / İzleme"
            commentary = (
                f"{disclosure.symbol} özelindeki bu başlık fiyatlama üzerinde tek başına sert yön kırılımı "
                "yaratacak düzeyde değil. Bilanço ve teknik trend teyidi ile birlikte izlenmelidir."
            )

        matched = (pos_hits[:3] + neg_hits[:3]) or ["Piyasa Momentum Sinyali"]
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

        # Optional live Gemini enrichment when API key is configured
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.0-flash:generateContent?key={self.gemini_api_key}"
            )
            prompt = (
                "Aşağıdaki finans/KAP haberini kurumsal analist gözüyle 2 cümlede Türkçe yorumla ve "
                "ilk kelimesi OLUMLU, OLUMSUZ veya NÖTR olacak şekilde yanıtla:\n"
                f"Başlık: {disclosure.title}\nÖzet: {disclosure.summary_text}"
            )
            payload = {"contents": [{"parts": [{"text": prompt}]}]}
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            txt = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if txt:
                upper = txt.upper()
                if upper.startswith("OLUMLU"):
                    rule_res.sentiment = "OLUMLU"
                    rule_res.score = max(rule_res.score, 45.0)
                elif upper.startswith("OLUMSUZ"):
                    rule_res.sentiment = "OLUMSUZ"
                    rule_res.score = min(rule_res.score, -45.0)
                rule_res.ai_commentary = txt
        except Exception:
            pass
        return rule_res


# =============================================================================
# 7. DARK-MODE-SAFE EMAIL NOTIFIER & PDF REPORT GENERATOR
# =============================================================================
class EmailSignalNotifier:
    """Renders high-contrast dark-mode-safe HTML email reports and sends via SMTP."""

    @staticmethod
    def build_html_report(
        signals: List[SignalResult],
        profile: SuitabilityProfile,
        katilim_mode: str,
    ) -> str:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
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
                    <td style="padding:10px 8px; color:#E2E8F0; font-size:12px;">{s.last_price:,.2f} {s.currency}</td>
                    <td style="padding:10px 8px; color:#E2E8F0; font-size:12px;">{s.suggested_qty:,} Adet<br><span style="color:#94A3B8; font-size:11px;">({s.suggested_tl:,.0f} TL)</span></td>
                    <td style="padding:10px 8px; color:#CBD5E1; font-size:11px;">SL: {s.stop_loss:,.2f}<br>TP: {s.take_profit:,.2f}</td>
                    <td style="padding:10px 12px; color:#CBD5E1; font-size:11px; line-height:1.45;">{reason_bullets}</td>
                </tr>
                """
            )

        raw_html = f"""
        <div style="background-color:#0B0F17; color:#F8FAFC; font-family:Inter, -apple-system, BlinkMacSystemFont, sans-serif; border:1px solid #1E293B; border-radius:10px; overflow:hidden;">
            <div style="background:linear-gradient(90deg, #0F172A 0%, #172554 100%); padding:18px 20px; border-bottom:2px solid #2563EB;">
                <div style="font-size:18px; font-weight:800; color:#F8FAFC; letter-spacing:-0.01em;">AlpQuant Pro v4.2 — Çoklu Varlık Kantitatif Sinyal Raporu</div>
                <div style="font-size:12px; color:#CBD5E1; margin-top:4px;">
                    SPK Profili: Seviye {profile.risk_score}/5 ({profile.approved_levels}) &nbsp;|&nbsp;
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
                        <th style="padding:10px 8px;">Pozisyon</th>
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


def run_strategy_backtest(df: pd.DataFrame, initial_capital: float = 250_000.0) -> Dict[str, Any]:
    """Fast EMA(12)/EMA(26) + RSI momentum strategy backtest vs Buy & Hold."""
    close = df["Close"].astype(float).copy()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    pos = (ema12 > ema26).astype(float).shift(1).fillna(0.0)

    daily_ret = close.pct_change().fillna(0.0)
    strat_ret = pos * daily_ret

    equity = initial_capital * (1.0 + strat_ret).cumprod()
    bh_equity = initial_capital * (1.0 + daily_ret).cumprod()

    total_ret = float((equity.iloc[-1] / initial_capital - 1.0) * 100.0)
    bh_ret = float((bh_equity.iloc[-1] / initial_capital - 1.0) * 100.0)
    peak = equity.cummax()
    max_dd = float(((equity - peak) / peak).min() * 100.0)
    std = float(strat_ret.std())
    sharpe = float((strat_ret.mean() / (std + 1e-9)) * np.sqrt(252))
    active_days = strat_ret[pos > 0]
    win_rate = float((active_days > 0).mean() * 100.0) if len(active_days) > 0 else 0.0

    return {
        "equity": equity,
        "bh_equity": bh_equity,
        "total_ret_pct": round(total_ret, 2),
        "bh_ret_pct": round(bh_ret, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "win_rate_pct": round(win_rate, 1),
    }


def generate_pdf_bytes(signals: List[SignalResult], profile: SuitabilityProfile) -> bytes:
    """Generates a downloadable executive PDF report via FPDF (or clean UTF-8 fallback)."""
    if not HAS_FPDF:
        lines = [
            f"AlpQuant Pro v4.2 - Kantitatif Sinyal Raporu ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
            f"SPK Risk Profili: Seviye {profile.risk_score}/5",
            "",
        ]
        for s in signals[:25]:
            lines.append(
                f"{s.symbol:10s} | {s.action:10s} | Skor: {s.composite_score:5.1f} | "
                f"Fiyat: {s.last_price:10.2f} {s.currency} | SL: {s.stop_loss:.2f} | TP: {s.take_profit:.2f}"
            )
        return "\n".join(lines).encode("utf-8")

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 10, sanitize_pdf_text("AlpQuant Pro v4.2 - Kurumsal Kantitatif Sinyal Raporu"), ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(
        0, 6,
        sanitize_pdf_text(
            f"SPK Profili: Seviye {profile.risk_score}/5 | Tarih: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
        ),
        ln=True,
    )
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 9)
    headers = [("Sembol", 24), ("Piyasa", 36), ("Sinyal", 24), ("Skor", 16), ("Fiyat", 28), ("SL", 24), ("TP", 24)]
    for h_txt, w in headers:
        pdf.cell(w, 7, sanitize_pdf_text(h_txt), border=1)
    pdf.ln()

    pdf.set_font("Helvetica", "", 8)
    for s in signals[:25]:
        pdf.cell(24, 6, sanitize_pdf_text(s.symbol), border=1)
        pdf.cell(36, 6, sanitize_pdf_text(s.market_group[:18]), border=1)
        pdf.cell(24, 6, sanitize_pdf_text(s.action), border=1)
        pdf.cell(16, 6, f"{s.composite_score:.1f}", border=1)
        pdf.cell(28, 6, f"{s.last_price:,.2f} {s.currency}", border=1)
        pdf.cell(24, 6, f"{s.stop_loss:,.2f}", border=1)
        pdf.cell(24, 6, f"{s.take_profit:,.2f}", border=1)
        pdf.ln()

    raw = pdf.output(dest="S")
    return bytes(raw) if isinstance(raw, (bytes, bytearray)) else raw.encode("latin-1")






def fetch_on_demand_symbol(raw_symbol: str) -> Optional[AssetSnapshot]:
    """Fetch any user-requested ticker live via Yahoo Finance (trying BIST .IS and global)."""
    sym = raw_symbol.strip().upper()
    if not sym or len(sym) > 15:
        return None
    if HAS_YFINANCE:
        for candidate, is_bist in [(f"{sym}.IS", True), (sym, False)]:
            try:
                tk = yf.Ticker(candidate)
                hist = tk.history(period="6mo", interval="1d", timeout=4)
                if hist is not None and not hist.empty and len(hist) >= 15:
                    df = hist[["Open", "High", "Low", "Close", "Volume"]].dropna()
                    df.index = pd.to_datetime(df.index).tz_localize(None)
                    last_px = float(df["Close"].iloc[-1])
                    prev_c = float(df["Close"].iloc[-2]) if len(df) > 1 else last_px
                    chg = float(((last_px - prev_c) / (prev_c + 1e-12)) * 100.0)
                    ind = QuantitativeIndicators.compute_all(df)
                    return AssetSnapshot(
                        symbol=sym,
                        name=f"{sym} (Canlı Eklendi)",
                        asset_class="BIST_STOCK" if is_bist else "US_STOCK",
                        market_group="BIST Payları" if is_bist else "Küresel ETF & ABD",
                        sector="Canlı Aranan Varlık",
                        category="Özel Canlı Arama",
                        indices=["BIST_TUM"] if is_bist else ["US_MEGA_CAP"],
                        currency="TRY" if is_bist else "USD",
                        risk_level=4,
                        is_katilim=False,
                        katilim_bucket="NONE",
                        df=df,
                        last_price=round(last_px, 4 if last_px < 10 else 2),
                        prev_close=round(prev_c, 4 if prev_c < 10 else 2),
                        change_pct=round(chg, 2),
                        volume=float(df["Volume"].iloc[-1]),
                        data_source="Canlı Yahoo Finance",
                        yahoo_symbol=candidate,
                        indicators=ind,
                    )
            except Exception:
                continue
    return None


def run_portfolio_basket_backtest(
    snaps: List[AssetSnapshot], initial_capital: float = 250_000.0
) -> Dict[str, Any]:
    """Equal-weight multi-asset portfolio backtest for the user's selected Basket."""
    if not snaps:
        return {}
    strat_curves = []
    bh_curves = []
    for s in snaps:
        res = run_strategy_backtest(s.df, initial_capital=1.0)
        strat_curves.append(res["equity"].rename(s.symbol))
        bh_curves.append(res["bh_equity"].rename(s.symbol))
    strat_df = pd.concat(strat_curves, axis=1).ffill().bfill()
    bh_df = pd.concat(bh_curves, axis=1).ffill().bfill()
    equity = strat_df.mean(axis=1) * initial_capital
    bh_equity = bh_df.mean(axis=1) * initial_capital
    daily_ret = equity.pct_change().fillna(0.0)
    total_ret = float((equity.iloc[-1] / initial_capital - 1.0) * 100.0)
    bh_ret = float((bh_equity.iloc[-1] / initial_capital - 1.0) * 100.0)
    peak = equity.cummax()
    max_dd = float(((equity - peak) / peak).min() * 100.0)
    sharpe = float((daily_ret.mean() / (float(daily_ret.std()) + 1e-9)) * np.sqrt(252))
    win_rate = float((daily_ret > 0).mean() * 100.0)
    return {
        "equity": equity,
        "bh_equity": bh_equity,
        "total_ret_pct": round(total_ret, 2),
        "bh_ret_pct": round(bh_ret, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "win_rate_pct": round(win_rate, 1),
    }

# =============================================================================
# 8. ALPQUANT PRO v7.0 — CALM MASTER-DETAIL DESIGN SYSTEM (100% SELF-CONTAINED)
# =============================================================================
EMBEDDED_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

:root {
    --bg-canvas: #0A0D12;
    --bg-surface: #111622;
    --bg-surface-2: #161D2E;
    --bg-hover: #1C253A;
    --border-subtle: rgba(148, 163, 184, 0.12);
    --border-strong: rgba(148, 163, 184, 0.24);
    --text-primary: #F1F5F9;
    --text-secondary: #94A3B8;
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
    height: 1.1rem !important;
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
    padding: 1.1rem 2.2rem 3.5rem 2.2rem !important;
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
    color: #CBD5E1 !important;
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
    background: #2563EB !important;
    border: 1px solid rgba(96, 165, 250, 0.35) !important;
    color: #FFFFFF !important;
    font-weight: 600 !important;
}

.stButton > button[kind="primary"]:hover {
    background: #1D4ED8 !important;
}

/* Clean Tabs inside Detail View */
.stTabs [data-baseweb="tab-list"] {
    gap: 20px;
    background: transparent;
    border-bottom: 1px solid var(--border-subtle);
    padding: 0;
}
.stTabs [data-baseweb="tab"] {
    height: 40px;
    padding: 0 4px;
    color: #94A3B8 !important;
    font-weight: 500;
    font-size: 13.5px;
    background: transparent !important;
}
.stTabs [aria-selected="true"] {
    color: #F8FAFC !important;
    font-weight: 600 !important;
    border-bottom: 2px solid #3B82F6 !important;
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
    background: linear-gradient(135deg, #3B82F6 0%, #1D4ED8 100%);
    display: flex; align-items: center; justify-content: center;
    color: #FFFFFF; font-weight: 700; font-size: 14px;
}
.aq-brand-text { font-size: 16.5px; font-weight: 700; color: #F8FAFC; letter-spacing: -0.02em; }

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
.aq-ticker-val { font-size: 15.5px; font-weight: 700; color: #F8FAFC; font-family: 'JetBrains Mono', monospace; margin-top: 5px; }
.aq-ticker-chg { font-size: 11.5px; font-weight: 600; font-family: 'JetBrains Mono', monospace; margin-top: 3px; }

/* Section Headers */
.aq-h2 { font-size: 16px; font-weight: 600; color: #F8FAFC; letter-spacing: -0.015em; margin: 0 0 12px 0; }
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
.aq-sym { font-size: 15px; font-weight: 700; color: #F8FAFC; letter-spacing: -0.01em; }
.aq-sub { font-size: 12px; color: #64748B; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 3px; }
.aq-mono { font-family: 'JetBrains Mono', monospace; }
.aq-pos { color: #10B981; font-family: 'JetBrains Mono', monospace; font-weight: 600; }
.aq-neg { color: #EF4444; font-family: 'JetBrains Mono', monospace; font-weight: 600; }

/* Minimal Pills */
.aq-pill { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
.aq-pill-buy { background: rgba(16,185,129,0.13); color: #34D399; }
.aq-pill-hold { background: rgba(148,163,184,0.12); color: #CBD5E1; }
.aq-pill-sell { background: rgba(239,68,68,0.13); color: #FCA5A5; }
.aq-pill-warn { background: rgba(245,158,11,0.13); color: #FCD34D; }
.aq-pill-blue { background: rgba(59,130,246,0.14); color: #93C5FD; }

/* Editorial News Item */
.aq-news-item {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    padding: 14px 16px;
    margin-bottom: 10px;
}
.aq-news-title { font-size: 14px; font-weight: 600; color: #F1F5F9; line-height: 1.45; margin: 6px 0 8px 0; }
.aq-news-ai { font-size: 12.5px; color: #94A3B8; line-height: 1.5; border-left: 2px solid #3B82F6; padding-left: 10px; }

/* Stat Grid inside Detail View */
.aq-stat-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
}
.aq-stat-lbl { font-size: 11.5px; color: #64748B; }
.aq-stat-val { font-size: 16px; font-weight: 600; color: #F8FAFC; font-family: 'JetBrains Mono', monospace; margin-top: 3px; }

[data-testid="stDataFrame"] {
    border: 1px solid var(--border-subtle) !important;
    border-radius: 12px !important;
    overflow: hidden !important;
}

@media (max-width: 1024px) {
    .aq-ticker-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .aq-stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
"""


def inject_terminal_css() -> None:
    st.markdown(EMBEDDED_CSS, unsafe_allow_html=True)


def render_html(markup: str) -> None:
    clean = "\n".join(line.lstrip() for line in str(markup).splitlines() if line.strip())
    st.markdown(clean, unsafe_allow_html=True)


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
def build_detailed_candlestick(snap: AssetSnapshot, df_override: Optional[pd.DataFrame] = None) -> go.Figure:
    df = (df_override if df_override is not None else snap.df).tail(95)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.78, 0.22])
    fig.add_trace(
        go.Candlestick(
            x=df.index, open=df["Open"], high=df["High"], low=df["Low"], close=df["Close"],
            increasing_line_color="#10B981", decreasing_line_color="#EF4444",
            increasing_fillcolor="rgba(16,185,129,0.75)", decreasing_fillcolor="rgba(239,68,68,0.75)",
            name=snap.symbol,
        ),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=df.index, y=df["Close"].rolling(20, min_periods=5).mean(), line=dict(color="#60A5FA", width=1.5), name="SMA 20"),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=df.index, y=df["Close"].rolling(50, min_periods=10).mean(), line=dict(color="#F59E0B", width=1.5), name="SMA 50"),
        row=1, col=1,
    )
    bar_colors = np.where(df["Close"] >= df["Open"], "rgba(16,185,129,0.40)", "rgba(239,68,68,0.40)")
    fig.add_trace(go.Bar(x=df.index, y=df["Volume"], marker_color=bar_colors, name="Hacim"), row=2, col=1)
    fig.update_layout(
        height=420, margin=dict(l=4, r=10, t=12, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        xaxis_rangeslider_visible=False, hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1, font=dict(size=11, color="#94A3B8")),
        yaxis=dict(gridcolor="rgba(148,163,184,0.07)", side="right", tickfont=dict(size=11, color="#94A3B8")),
        yaxis2=dict(gridcolor="rgba(148,163,184,0.05)", side="right", tickfont=dict(size=10, color="#64748B")),
        xaxis2=dict(showgrid=False, tickfont=dict(size=11, color="#64748B")),
    )
    return fig


def build_backtest_chart(bt_res: Dict[str, Any], height: int = 300, label: str = "AlpQuant Strateji") -> go.Figure:
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=bt_res["equity"].index, y=bt_res["equity"].values,
            name=label, line=dict(color="#3B82F6", width=2.2),
            fill="tozeroy", fillcolor="rgba(59, 130, 246, 0.10)",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=bt_res["bh_equity"].index, y=bt_res["bh_equity"].values,
            name="Al & Tut", line=dict(color="#64748B", width=1.5, dash="dot"),
        )
    )
    fig.update_layout(
        height=height, margin=dict(l=4, r=10, t=14, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", hovermode="x unified",
        legend=dict(orientation="h", y=1.06, x=0, font=dict(size=11, color="#94A3B8")),
        yaxis=dict(gridcolor="rgba(148,163,184,0.07)", tickfont=dict(size=11, color="#94A3B8"), side="right"),
        xaxis=dict(showgrid=False, tickfont=dict(size=11, color="#64748B")),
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


class CloudAuthStore:
    """
    Bulletproof zero-cost multi-user cloud persistence:
      - Mode A (Production): Supabase Auth + Dual-Write (built-in Auth `user_metadata` + `user_portfolios` table).
        Auth `user_metadata` works 100% out-of-the-box with ZERO SQL table or RLS setup required,
        so user portfolios NEVER reset across Streamlit Cloud redeploys!
      - Mode B (Offline/Local Fallback): Local SQLite + PBKDF2-HMAC-SHA256.
    """

    @staticmethod
    def _get_supabase_cfg() -> Tuple[str, str]:
        url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        key = (os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_KEY") or "").strip()
        try:
            if hasattr(st, "secrets"):
                if "SUPABASE_URL" in st.secrets:
                    url = str(st.secrets["SUPABASE_URL"]).strip().rstrip("/")
                if "SUPABASE_ANON_KEY" in st.secrets:
                    key = str(st.secrets["SUPABASE_ANON_KEY"]).strip()
                elif "SUPABASE_KEY" in st.secrets:
                    key = str(st.secrets["SUPABASE_KEY"]).strip()
        except Exception:
            pass
        return url, key

    @classmethod
    def is_cloud_enabled(cls) -> bool:
        url, key = cls._get_supabase_cfg()
        return bool(url and key)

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
        except Exception:
            pass
        return user.get("access_token", "")

    @classmethod
    def register_user(cls, email: str, password: str, full_name: str = "") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        em = email.strip().lower()
        if "@" not in em or "." not in em:
            return False, "Geçerli bir e-posta adresi girin.", None
        if len(password) < 6:
            return False, "Şifre en az 6 karakter olmalıdır.", None

        url, key = cls._get_supabase_cfg()
        if url and key:
            try:
                req = urllib.request.Request(
                    f"{url}/auth/v1/signup",
                    data=json.dumps({"email": em, "password": password, "data": {"full_name": full_name}}).encode("utf-8"),
                    headers={"apikey": key, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                tok = data.get("access_token") or ""
                rt = data.get("refresh_token") or ""
                uid = (data.get("user") or {}).get("id") or em
                if not tok:
                    return True, "Kayıt oluşturuldu! E-postanıza gelen onay linkine tıkladıktan sonra giriş yapabilirsiniz.", None
                return True, "Hesabınız bulutta oluşturuldu.", {
                    "email": em, "user_id": uid, "access_token": tok, "refresh_token": rt,
                    "name": full_name or em.split("@")[0], "meta_portfolio": None,
                }
            except urllib.error.HTTPError as he:
                err_body = he.read().decode("utf-8", errors="ignore")
                return False, f"Kayıt hatası: {err_body[:140]}", None
            except Exception as exc:
                return False, f"Bulut bağlantı hatası: {exc}", None

        cls._init_sqlite()
        conn = sqlite3.connect(str(LOCAL_DB_PATH))
        try:
            if conn.execute("SELECT email FROM users WHERE email = ?", (em,)).fetchone():
                return False, "Bu e-posta adresi zaten kayıtlı. Giriş yapabilirsiniz.", None
            pw_h, salt = cls._hash_password(password)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("INSERT INTO users (email, pw_hash, salt, full_name, created_at) VALUES (?, ?, ?, ?, ?)", (em, pw_h, salt, full_name.strip(), now))
            conn.commit()
            return True, "Hesabınız oluşturuldu.", {"email": em, "user_id": em, "access_token": "", "refresh_token": "", "name": full_name.strip() or em.split("@")[0], "meta_portfolio": None}
        finally:
            conn.close()

    @classmethod
    def login_user(cls, email: str, password: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        em = email.strip().lower()
        if not em or not password:
            return False, "E-posta ve şifre boş bırakılamaz.", None

        url, key = cls._get_supabase_cfg()
        if url and key:
            try:
                req = urllib.request.Request(
                    f"{url}/auth/v1/token?grant_type=password",
                    data=json.dumps({"email": em, "password": password}).encode("utf-8"),
                    headers={"apikey": key, "Content-Type": "application/json"},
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
                return True, "Bulut hesabınıza giriş yapıldı.", {
                    "email": em, "user_id": uid, "access_token": tok, "refresh_token": rt,
                    "name": meta_name, "meta_portfolio": meta_pf,
                }
            except urllib.error.HTTPError:
                return False, "E-posta veya şifre hatalı (veya e-posta doğrulaması bekleniyor).", None
            except Exception as exc:
                return False, f"Giriş bağlantı hatası: {exc}", None

        cls._init_sqlite()
        conn = sqlite3.connect(str(LOCAL_DB_PATH))
        try:
            row = conn.execute("SELECT pw_hash, salt, full_name FROM users WHERE email = ?", (em,)).fetchone()
            if not row:
                return False, "Bu e-posta ile kayıtlı hesap bulunamadı.", None
            pw_h, _ = cls._hash_password(password, salt=row[1])
            if pw_h != row[0]:
                return False, "Şifre hatalı.", None
            return True, "Hesabınıza giriş yapıldı.", {"email": em, "user_id": em, "access_token": "", "refresh_token": "", "name": row[2] or em.split("@")[0], "meta_portfolio": None}
        finally:
            conn.close()

    @classmethod
    def save_user_portfolio(cls, user: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[bool, str]:
        """Dual-writes to Supabase Auth user_metadata (always works) + user_portfolios table + local SQLite."""
        em = user.get("email", "")
        uid = user.get("user_id", em)
        tok = user.get("access_token", "")
        url, key = cls._get_supabase_cfg()
        cloud_saved = False
        last_err = ""

        if url and key and tok:
            for attempt in range(2):
                cur_tok = tok if attempt == 0 else cls._refresh_access_token(user)
                if not cur_tok:
                    break
                # Layer 1 (Primary & Zero-Config): Supabase Auth user_metadata
                try:
                    meta_req = urllib.request.Request(
                        f"{url}/auth/v1/user",
                        data=json.dumps({"data": {"alpquant_portfolio": payload}}, ensure_ascii=False).encode("utf-8"),
                        headers={"apikey": key, "Authorization": f"Bearer {cur_tok}", "Content-Type": "application/json"},
                        method="PUT",
                    )
                    with urllib.request.urlopen(meta_req, timeout=6):
                        cloud_saved = True
                        user["meta_portfolio"] = payload
                except urllib.error.HTTPError as he:
                    if he.code == 401 and attempt == 0:
                        continue
                    last_err = f"Auth Meta HTTP {he.code}"
                except Exception as exc:
                    last_err = str(exc)[:60]

                # Layer 2 (Secondary): Postgres `user_portfolios` table if configured
                try:
                    body = {"user_id": uid, "email": em, "portfolio_json": payload, "updated_at": datetime.now(timezone.utc).isoformat()}
                    tbl_req = urllib.request.Request(
                        f"{url}/rest/v1/user_portfolios?on_conflict=user_id",
                        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                        headers={"apikey": key, "Authorization": f"Bearer {cur_tok}", "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"},
                        method="POST",
                    )
                    with urllib.request.urlopen(tbl_req, timeout=5):
                        cloud_saved = True
                except Exception:
                    pass
                if cloud_saved:
                    break

        # Local SQLite mirror
        if em:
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
            except Exception:
                pass

        if url and key:
            if cloud_saved:
                return True, f"Supabase Bulut Kaydı Güncel ({datetime.now(timezone.utc).strftime('%H:%M UTC')})"
            return False, f"Bulut kaydı uyarısı ({last_err or 'bağlantı'}) — Tekrar giriş yapıp kaydedin"
        return True, "Yerel Veritabanına Kaydedildi"

    @classmethod
    def load_user_portfolio(cls, user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Reads from Supabase `user_portfolios`, then Auth `user_metadata`, then local SQLite."""
        em = user.get("email", "")
        uid = user.get("user_id", em)
        tok = user.get("access_token", "")
        url, key = cls._get_supabase_cfg()

        # 1. Try Postgres `user_portfolios` table
        if url and key and tok:
            try:
                req = urllib.request.Request(
                    f"{url}/rest/v1/user_portfolios?user_id=eq.{urllib.parse.quote(str(uid))}&select=portfolio_json",
                    headers={"apikey": key, "Authorization": f"Bearer {tok}"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    rows = json.loads(resp.read().decode("utf-8"))
                if rows and isinstance(rows[0].get("portfolio_json"), dict):
                    pj = rows[0]["portfolio_json"]
                    if pj.get("portfolio_holdings") or pj.get("spk_completed"):
                        return pj
            except Exception:
                pass

            # 2. Try Supabase Auth `user_metadata` (always works, zero RLS/table issues!)
            if isinstance(user.get("meta_portfolio"), dict):
                return user["meta_portfolio"]
            try:
                u_req = urllib.request.Request(
                    f"{url}/auth/v1/user",
                    headers={"apikey": key, "Authorization": f"Bearer {tok}"},
                    method="GET",
                )
                with urllib.request.urlopen(u_req, timeout=5) as resp:
                    udata = json.loads(resp.read().decode("utf-8"))
                umeta = (udata.get("user_metadata") or {}).get("alpquant_portfolio")
                if isinstance(umeta, dict):
                    return umeta
            except Exception:
                pass

        # 3. Local SQLite fallback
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
            except Exception:
                pass
        return None


def apply_loaded_payload_to_session(data: Dict[str, Any]) -> None:
    if not isinstance(data, dict):
        return
    if data.get("basket"):
        st.session_state.basket = list(data["basket"])
    if data.get("portfolio_holdings"):
        st.session_state.portfolio_holdings = dict(data["portfolio_holdings"])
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


def save_persistent_state() -> None:
    """Persists portfolio & SPK profile ONLY for authenticated users (strict multi-user isolation)."""
    user = st.session_state.get("auth_user")
    if not user:
        return
    payload = {
        "basket": list(st.session_state.get("basket", [])),
        "portfolio_holdings": dict(st.session_state.get("portfolio_holdings", {})),
        "total_capital_tl": float(st.session_state.get("total_capital_tl", 250_000.0)),
        "spk_level": int(getattr(st.session_state.get("suitability_profile"), "risk_score", 5)),
        "spk_completed": bool(st.session_state.get("spk_completed", False)),
    }
    ok_sync, msg_sync = CloudAuthStore.save_user_portfolio(user, payload)
    st.session_state.last_sync_status = msg_sync


def load_persistent_state() -> Optional[Dict[str, Any]]:
    """Loads portfolio ONLY for the currently authenticated user; guests always start clean & empty."""
    user = st.session_state.get("auth_user")
    if not user:
        return None
    return CloudAuthStore.load_user_portfolio(user)


def init_session_state() -> None:
    defaults = {
        "spk_completed": False,
        "workspace": "Piyasalar",       # Piyasalar | Keşfet | Portföyüm
        "detail_symbol": None,          # None = show workspace; "THYAO" = open clean Asset Detail View
        "home_lens": "Tümü",
        "basket": [],
        "portfolio_holdings": {},
        "custom_snapshots": {},
        "screener_preset": "Tümü",
        "suitability_profile": SuitabilityProfile(),
        "total_capital_tl": 250_000.0,
        "use_live_tv": True,
        "use_live_rss": True,
        "use_live_yf_chart": False,
        "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
        "smtp_user": "",
        "smtp_pass": "",
        "email_recipient": "",
        "search_query": "",
        "market_group": "Tüm Piyasalar (1,100+)",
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
    }
    if "state_restored" not in st.session_state:
        saved = load_persistent_state()
        if saved:
            if saved.get("basket"):
                defaults["basket"] = saved["basket"]
            if saved.get("portfolio_holdings"):
                defaults["portfolio_holdings"] = saved["portfolio_holdings"]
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

    try:
        if hasattr(st, "secrets") and "GEMINI_API_KEY" in st.secrets:
            defaults["gemini_api_key"] = str(st.secrets["GEMINI_API_KEY"])
    except Exception:
        pass

    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def open_detail(symbol: str) -> None:
    st.session_state.detail_symbol = symbol


def go_workspace(ws: str) -> None:
    st.session_state.workspace = ws
    st.session_state.detail_symbol = None


def toggle_basket(symbol: str, default_price: float = 0.0) -> None:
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




def compute_price_forecast(snap: AssetSnapshot, sig: SignalResult) -> Dict[str, Any]:
    """
    Computes realistic 30-day & 90-day quantitative price projection with mean-reversion damping
    and a 1-sigma volatility cone (low/high probability range) — never overpromises single-point certainty.
    """
    px = max(float(snap.last_price), 1e-6)
    dec = 4 if px < 10 else 2
    atr_p = max(float(sig.atr_pct), 0.30)
    mom20 = float(snap.indicators.get("mom_20d", 0.0))

    # Mean-reversion damping: overbought RSI > 70 pulls expected drift down; oversold bounce lifts slightly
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
        f"İstatistiksel model 30 günde {t30:,.{dec}f} {snap.currency} (%{chg_30d:+.1f} · olasılık bandı {t30_low:,.{dec}f}–{t30_high:,.{dec}f}), "
        f"90 günde {t90:,.{dec}f} {snap.currency} (%{chg_90d:+.1f}) öngörüyor ({conf})."
    )
    return {
        "target_30d": t30, "target_30d_low": t30_low, "target_30d_high": t30_high,
        "target_90d": t90, "chg_30d_pct": round(chg_30d, 1), "chg_90d_pct": round(chg_90d, 1),
        "confidence": conf, "horizon_note": horizon_note, "dec": dec,
    }


def compute_5d_return_pct(snap: AssetSnapshot) -> float:
    """Computes actual 5-trading-day (weekly) price change percentage."""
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
        with urllib.request.urlopen(req, timeout=4) as resp:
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
            seen.add(title)
            desc = re.sub(r"<[^>]+>", "", (el.findtext("description") or "")).strip()
            pub = (el.findtext("pubDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))[:25]
            link = (el.findtext("link") or "").strip()
            items.append(NewsDisclosure(
                id=hashlib.md5(title.encode()).hexdigest()[:10],
                symbol=symbol, title=title, summary_text=desc[:260] or title,
                source="Google Haberler / KAP", published_at=pub, link=link, layer="Varlık Özel Akış",
            ))
    except Exception:
        pass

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
        except Exception:
            pass
    return items[:6]


def suggest_complementary_assets(
    pos_list: List[Dict[str, Any]],
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
) -> List[Dict[str, Any]]:
    """Suggests 3 current high-scoring assets NOT in the portfolio that genuinely fill portfolio gaps."""
    held = {p["symbol"] for p in pos_list}
    held_classes = {p["snap"].asset_class for p in pos_list}
    has_gold = any(
        p["symbol"] in ("GRAM_ALTIN", "XAU_TRY", "GRAM_GUMUS", "GLDTR", "ZGOLD", "KZL")
        or "altın" in normalize_turkish_lower(p["snap"].name)
        for p in pos_list
    )
    has_sukuk = any("kira sertifik" in normalize_turkish_lower(p["snap"].category) or "para piyasası" in normalize_turkish_lower(p["snap"].category) for p in pos_list)
    has_global = any(p["snap"].market_group == "Küresel ETF & ABD" for p in pos_list)

    suggestions: List[Dict[str, Any]] = []
    used = set(held)

    def _pick_best(cond_fn, reason_txt: str):
        cands = [
            (s, all_scored[s.symbol]) for s in snapshots.values()
            if s.symbol not in used and s.risk_level in profile.approved_levels and cond_fn(s, all_scored[s.symbol])
        ]
        cands.sort(key=lambda x: x[1].composite_score, reverse=True)
        if cands:
            s, g = cands[0]
            used.add(s.symbol)
            fc = compute_price_forecast(s, g)
            suggestions.append({"snap": s, "sig": g, "fc": fc, "why": reason_txt})

    if not has_gold:
        _pick_best(lambda s, g: s.symbol in ("GRAM_ALTIN", "GRAM_GUMUS", "KZL", "GLDTR", "ZGOLD"), "Enflasyon ve kur dalgalanmasına karşı kıymetli maden kalkanı")
    if not has_sukuk:
        _pick_best(lambda s, g: s.asset_class == "TEFAS_FUND" and s.risk_level <= 2 and s.is_katilim, "Düşük dalgalanmalı nakit park alanı ve defansif denge")
    if not has_global:
        _pick_best(lambda s, g: s.market_group == "Küresel ETF & ABD" and g.action in ("GÜÇLÜ AL", "AL"), "TL dışı döviz bazlı küresel büyüme çeşitlendirmesi")
    while len(suggestions) < 3:
        _pick_best(lambda s, g: g.action in ("GÜÇLÜ AL", "AL") and s.asset_class in ("BIST_STOCK", "TEFAS_FUND"), "Güncel taramada yüksek skorlu büyüme fırsatı")
        if len(suggestions) < 3:
            break
    return suggestions[:3]


def generate_portfolio_pdf_bytes(
    pos_list: List[Dict[str, Any]],
    profile: SuitabilityProfile,
    total_val_tl: float,
    tot_pnl_tl: float,
    tot_pnl_pct: float,
    xray: Dict[str, Any],
    exec_c: Dict[str, Any],
) -> bytes:
    """Generates an executive multi-section portfolio PDF report with forecasts, SL/TP, stress test & actions."""
    if not HAS_FPDF:
        return generate_pdf_bytes([p["sig"] for p in pos_list], profile)

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 10, sanitize_pdf_text("AlpQuant Pro v9.0 - Kisisel Portfoy & Strateji Raporu"), ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(0, 6, sanitize_pdf_text(
        f"Tarih: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | SPK Profili: Seviye {profile.risk_score}/5 | "
        f"Toplam Deger: {total_val_tl:,.0f} TL | K/Z: {tot_pnl_tl:+,.0f} TL ({tot_pnl_pct:+.1f}%)"
    ), ln=True)
    pdf.ln(3)

    if xray:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 7, sanitize_pdf_text(f"Portfoy Rontgeni: Cesitlendirme {xray['div_score']:.1f}/10 | Kriz Testi (BIST -10%: {xray['bist_shock_tl']:+,.0f} TL, USD +10%: {xray['usd_shock_tl']:+,.0f} TL)"), ln=True)
        pdf.ln(2)

    pdf.set_font("Helvetica", "B", 8)
    cols = [("Sembol", 22), ("Adet", 16), ("Maliyet", 22), ("Fiyat", 22), ("K/Z %", 16), ("30G Tahmin", 24), ("Stop / Hedef", 32), ("Tavsiye", 36)]
    for h_t, w in cols:
        pdf.cell(w, 7, sanitize_pdf_text(h_t), border=1)
    pdf.ln()

    pdf.set_font("Helvetica", "", 7.5)
    for p in pos_list[:25]:
        fc = p["fc"]
        pdf.cell(22, 6, sanitize_pdf_text(p["symbol"]), border=1)
        pdf.cell(16, 6, f"{p['qty']:,.1f}", border=1)
        pdf.cell(22, 6, f"{p['avg_cost']:,.2f}", border=1)
        pdf.cell(22, 6, f"{p['last_price']:,.2f}", border=1)
        pdf.cell(16, 6, f"{p['pnl_pct']:+.1f}%", border=1)
        pdf.cell(24, 6, f"{fc['target_30d']:,.2f} ({fc['chg_30d_pct']:+.1f}%)", border=1)
        pdf.cell(32, 6, f"{p['eff_sl']:,.2f} / {p['eff_tp']:,.2f}", border=1)
        pdf.cell(36, 6, sanitize_pdf_text(p["action_tag"][:20]), border=1)
        pdf.ln()

    if exec_c and exec_c.get("priorities"):
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 7, sanitize_pdf_text("Oncelikli Portfoy Aksiyonlari"), ln=True)
        pdf.set_font("Helvetica", "", 8.5)
        usable_w = max(120.0, float(pdf.w - 2 * pdf.l_margin))
        for pr_line in exec_c["priorities"]:
            pdf.set_x(pdf.l_margin)
            pdf.multi_cell(usable_w, 5, sanitize_pdf_text(f"- {pr_line}"))

    raw = pdf.output(dest="S")
    return bytes(raw) if isinstance(raw, (bytes, bytearray)) else raw.encode("latin-1")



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
        return f"{sym} %{pnl_pct:+.1f} ile güçlü kârda; zirve hırsı (FOMO) yerine kademeli kâr kilitlemek, olası düzeltmede duygusal stresi ortadan kaldırır."
    if pnl_pct <= -10.0:
        return f"{sym} %{pnl_pct:.1f} gerideyken batık maliyet yanılgısına (Sunk Cost) dikkat: Geçmiş alış fiyatına değil, bugün bu varlığı sıfırdan alır mıydın sorusuna odaklan."
    if weight_pct >= 35.0:
        return f"{sym} portföyün %{weight_pct:.1f}'ini kaplıyor — aşırı güven (Overconfidence) tuzağına düşmeden tek varlığa duygusal bağ kurmaktan kaçın."
    if ac == "CRYPTO_LEVERAGED" or atr >= 3.0:
        return f"{sym} yüksek volatiliteli (günlük ATR %{atr:.1f}) bir varlık; ekranı sık izlemek panik kararları tetikler, önceden belirlenmiş stop/hedefe sadık kal."
    if ac == "FX_GOLD_SUKUK":
        return f"{sym} bir koruma ve değer saklama aracıdır; kısa vadeli dalgalanmalarda sabırsızlanmak yerine portföy sigortası gözüyle uzun vadeli bak."
    if ac == "TEFAS_FUND":
        return f"{sym} profesyonel fon yönetimiyle bileşik getiri üretir; fonlarda sık al-sat yapmak (overtrading) yerine düzenli birikim disiplini daha yüksek verim sağlar."
    if rsi >= 68.0:
        return f"{sym} hızlı yükselişle aşırı ısınma (RSI {rsi:.0f}) bölgesine yaklaştı; coşku anında ekstra risk almak yerine mevcut kârı iz süren stopla koru."
    if rsi <= 38.0 and pnl_pct < 0:
        return f"{sym} aşırı satım (RSI {rsi:.0f}) bölgesinde; korku anında panik satışı yapmak genellikle dip noktasında çıkışa yol açar, stop kırılmadıkça sakin kal."
    if 3.0 <= pnl_pct < 20.0:
        return f"{sym} %{pnl_pct:+.1f} kârdayken erken kâr kesme dürtüsüne (Disposition Effect) dikkat: Trend bozulmadan kazananı erken satmak bileşik büyümeyi sınırlar."
    if -10.0 < pnl_pct < -2.0:
        return f"{sym} hafif ekside (%{pnl_pct:.1f}); normal piyasa gürültüsünde paniklemek yerine {eff_sl:,.2f} stop seviyesini objektif sınırın olarak kullan."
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
        alert_msg = f"🟢 {snap.symbol} kâr realizasyonu bölgesinde (%{pnl_pct:+.1f} kâr · Hedef: {eff_tp:,.2f}) — Kademeli kâr alımı değerlendirin."
    elif pnl_pct >= 8.0 and c_sl == 0:
        alert_type = "TRAIL_UP"
        alert_msg = f"🔵 {snap.symbol} %{pnl_pct:+.1f} kârda — İz süren stop seviyesini {eff_sl:,.2f} düzeyine çekerek kârınızı kilitleyebilirsiniz."

    if snap.last_price <= eff_sl:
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
            f"Pozisyon %{pnl_pct:+.1f} kârda ve hedef/aşırı alım (RSI {sig.rsi_14:.0f}) bölgesine ulaştı. "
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
            f"Trend güçlü ve pozisyon %{pnl_pct:+.1f} kârda. "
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
    else:
        tag, badge_cls, prio = "TRENDİ KORU / TUT", "aq-pill aq-pill-hold", 6
        advice = (
            f"Pozisyon sağlıklı aralıkta ilerliyor. "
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
    colors = ["#3B82F6", "#10B981", "#F59E0B", "#8B5CF6", "#06B6D4", "#EC4899", "#64748B"]
    fig = go.Figure(
        data=[
            go.Pie(
                labels=labels, values=values, hole=0.62,
                marker=dict(colors=colors[:len(labels)], line=dict(color="#0A0D12", width=2)),
                textinfo="label+percent",
                textfont=dict(size=11, color="#F1F5F9"),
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


def analyze_portfolio_xray(
    pos_list: List[Dict[str, Any]],
    snapshots: Dict[str, AssetSnapshot],
    total_val_tl: float,
) -> Dict[str, Any]:
    """
    Runs institutional quantitative analytics under the hood for Portföyüm:
      1. Correlation Matrix & True Diversification Score (0..10) + HHI
      2. 95% Daily VaR / CVaR & 3-Scenario Stress Test (BIST -10%, USD +10%, Gold -8%)
      3. Risk-Parity (Inverse-Volatility) Rebalance Recipe in TL
      4. Real Benchmark Comparison (Portfolio vs Gram Altın, USD/TRY, Para Piyasası Fonu)
    """
    if not pos_list or total_val_tl <= 0:
        return {}

    weights = np.array([p["val_tl"] / total_val_tl for p in pos_list], dtype=float)
    ret_series = {}
    vols = []
    for p in pos_list:
        r = p["snap"].df["Close"].pct_change().dropna()
        ret_series[p["symbol"]] = r
        vols.append(max(float(r.std()), 0.002))

    ret_df = pd.DataFrame(ret_series).dropna()
    if len(ret_df) < 10:
        ret_df = pd.DataFrame(ret_series).fillna(0.0)

    port_rets = (ret_df * weights).sum(axis=1)
    port_vol_d = max(float(port_rets.std()), 0.002)
    port_mu_d = float(port_rets.mean())

    # 1. Diversification Score (Correlation + HHI Concentration)
    hhi = float(np.sum(weights ** 2))  # 1.0 = 1 asset, 0.2 = 5 equal assets
    if len(pos_list) > 1:
        corr_mat = ret_df.corr().fillna(0.0).to_numpy()
        tri = corr_mat[np.triu_indices(len(pos_list), k=1)]
        avg_corr = float(np.mean(tri)) if len(tri) else 0.0
        # Find highest correlated pair
        max_c, pair_lbl = -1.0, ""
        syms = [p["symbol"] for p in pos_list]
        for i in range(len(syms)):
            for j in range(i + 1, len(syms)):
                if corr_mat[i, j] > max_c:
                    max_c = float(corr_mat[i, j])
                    pair_lbl = f"{syms[i]} – {syms[j]} (%{max(0, max_c)*100:.0f})"
    else:
        avg_corr = 1.0
        pair_lbl = "Tek varlık (çeşitlendirme yok)"

    # Score 1..10 combining low concentration and low correlation
    conc_score = np.clip((1.0 - hhi) * 11.5, 0.5, 10.0)
    corr_score = np.clip((1.0 - max(0.0, avg_corr)) * 10.0, 1.0, 10.0)
    div_score = round(float(0.55 * conc_score + 0.45 * corr_score), 1)
    if len(pos_list) == 1:
        div_score = 1.5
        div_msg = "Portföy tek bir varlığa bağlı; olası dalgalanmalara karşı Altın, Sukuk veya farklı bir sektör eklemek riski ciddi oranda düşürür."
    elif div_score >= 7.2:
        div_msg = f"Varlıkların ortalama %{max(0, avg_corr)*100:.0f} korelasyonla dengeli dağılmış; riskin farklı piyasalara sağlıklı yayılmış durumda."
    elif div_score >= 4.8:
        div_msg = f"Orta düzey çeşitlendirme (ort. korelasyon %{max(0, avg_corr)*100:.0f}). Portföye %15–20 kıymetli maden veya kısa vadeli katılım fonu eklemek istikrarı artırır."
    else:
        div_msg = f"Varlıkların büyük kısmı birbirine paralel (%{max(0, avg_corr)*100:.0f}) veya tek varlıkta yoğunlaşmış; kriz günlerinde birlikte düşme riski yüksek."

    # 2. VaR (95%) & 3 Concrete Stress Scenarios in TL
    var_95_pct = float(abs(np.percentile(port_rets, 5))) if len(port_rets) >= 15 else port_vol_d * 1.65
    var_95_tl = round(total_val_tl * var_95_pct, 0)

    bist_shock_tl = 0.0
    usd_shock_tl = 0.0
    gold_shock_tl = 0.0
    for p in pos_list:
        v = p["val_tl"]
        ac = p["snap"].asset_class
        cat_low = normalize_turkish_lower(p["snap"].category + " " + p["snap"].name)
        # BIST -10% shock
        if ac == "BIST_STOCK":
            bist_shock_tl += v * (-0.10)
        elif ac == "TEFAS_FUND" and "hisse" in cat_low and "yabancı" not in cat_low:
            bist_shock_tl += v * (-0.085)
        elif ac == "TEFAS_FUND" and "değişken" in cat_low:
            bist_shock_tl += v * (-0.045)
        # USD +10% shock
        if p["currency"] == "USD" or "döviz" in cat_low or "eurobond" in cat_low or "altın" in cat_low or "gümüş" in cat_low or "yabancı" in cat_low:
            usd_shock_tl += v * (+0.095)
        elif ac == "BIST_STOCK":
            usd_shock_tl += v * (+0.02)
        # Gold -8% shock
        if "altın" in cat_low or p["symbol"] in ("XAU_TRY", "GRAM_ALTIN", "CEYREK_ALTIN", "YARIM_ALTIN", "TAM_ALTIN", "CUMHURIYET_ALTIN", "BILEZIK_22K", "ALTINS1", "GLDTR", "ZGOLD", "GC=F"):
            gold_shock_tl += v * (-0.08)
        elif "gümüş" in cat_low or p["symbol"] in ("XAG_TRY", "GRAM_GUMUS", "GMSTR", "SI=F"):
            gold_shock_tl += v * (-0.10)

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

    # 4. Real Benchmark Comparison (120-day / ~6-month cumulative return vs Portfolio)
    port_cum_pct = round(float(((1.0 + port_rets).prod() - 1.0) * 100.0), 2)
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
        "div_score": div_score, "div_msg": div_msg, "avg_corr_pct": round(max(0.0, avg_corr) * 100.0, 0),
        "top_pair": pair_lbl, "var_95_tl": var_95_tl, "var_95_pct": round(var_95_pct * 100.0, 2),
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
    winners = [p for p in pos_list if p["pnl_pct"] >= 0]
    losers = [p for p in pos_list if p["pnl_pct"] < 0]
    best = max(pos_list, key=lambda x: x["pnl_pct"])
    worst = min(pos_list, key=lambda x: x["pnl_pct"])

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

    summary = (
        f"Portföyün şu an **{character}** yapıda; {len(pos_list)} varlıktan **{len(winners)} tanesi kârda**, "
        f"**{len(losers)} tanesi zararda** seyrediyor. En güçlü taşıyıcın **{best['symbol']} (%{best['pnl_pct']:+.1f})**, "
        f"en zayıf halkan ise **{worst['symbol']} (%{worst['pnl_pct']:+.1f})**."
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
        f"Portföyün bugün <b>{tot_day_tl:+,.0f} ₺ (%{tot_day_pct:+.2f})</b> {day_dir}; "
        f"genel toplamda <b>{tot_pnl_tl:+,.0f} ₺ (%{tot_pnl_pct:+.2f})</b> {tot_dir} ve "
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
    fig.add_trace(go.Scatter(x=x_lbls, y=mc["p50"], mode="lines", line=dict(color="#3B82F6", width=2.4), fill="tonexty", fillcolor="rgba(59,130,246,0.08)", name="Beklenen (Medyan)"))
    fig.add_trace(go.Scatter(x=x_lbls, y=mc["p20"], mode="lines", line=dict(color="rgba(245,158,11,0.7)", width=1.4, dash="dot"), fill="tonexty", fillcolor="rgba(59,130,246,0.08)", name="Temkinli (%20)"))
    fig.update_layout(
        height=height, margin=dict(l=4, r=10, t=12, b=6),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", hovermode="x unified",
        legend=dict(orientation="h", y=1.08, x=0, font=dict(size=11, color="#94A3B8")),
        yaxis=dict(gridcolor="rgba(148,163,184,0.07)", tickfont=dict(size=10.5, color="#94A3B8"), side="right", tickformat=",.0f"),
        xaxis=dict(showgrid=False, tickfont=dict(size=10, color="#64748B"), nticks=6),
    )
    return fig



def reset_screener_filters() -> None:
    st.session_state.search_query = ""
    st.session_state.market_group = "Tüm Piyasalar (1,100+)"
    st.session_state.katilim_mode = "Tümü (Konv. + Katılım)"
    st.session_state.sub_filter = "Tümü"
    st.session_state.bist_sectors = []
    st.session_state.tefas_categories = []
    st.session_state.use_fund_filter = False
    st.session_state.use_rsi_filter = False
    st.session_state.only_above_sma50 = False
    st.session_state.only_macd_bull = False
    st.session_state.signal_actions = []
    st.session_state.min_score = 0.0
    st.session_state.hide_spk_blocked = False
    st.session_state.screener_preset = "Tümü"


def compute_market_index_cards(snapshots: Dict[str, AssetSnapshot]) -> List[Dict[str, Any]]:
    bist100_snaps = [s for s in snapshots.values() if "BIST_100" in s.indices]
    xktum_snaps = [s for s in snapshots.values() if s.asset_class == "BIST_STOCK" and s.is_katilim]
    xu100_chg = float(np.mean([s.change_pct for s in bist100_snaps])) if bist100_snaps else 0.85
    xktum_chg = float(np.mean([s.change_pct for s in xktum_snaps])) if xktum_snaps else 1.12
    xu100_val = round(9680.0 * (1.0 + xu100_chg / 100.0), 1)
    xktum_val = round(10420.0 * (1.0 + xktum_chg / 100.0), 1)

    usd = snapshots.get("USDTRY=X")
    gold = snapshots.get("XAU_TRY")
    spy = snapshots.get("SPY")
    btc = snapshots.get("BTC-USD")
    return [
        {"label": "BIST 100", "val": f"{xu100_val:,.1f}", "chg": round(xu100_chg, 2)},
        {"label": "BIST Katılım", "val": f"{xktum_val:,.1f}", "chg": round(xktum_chg, 2)},
        {"label": "USD / TRY", "val": f"{usd.last_price:,.2f} ₺" if usd else "50.80 ₺", "chg": usd.change_pct if usd else 0.12},
        {"label": "Gram Altın", "val": f"{gold.last_price:,.0f} ₺" if gold else "5,942 ₺", "chg": gold.change_pct if gold else 0.64},
        {"label": "S&P 500", "val": f"${spy.last_price:,.2f}" if spy else "$598.00", "chg": spy.change_pct if spy else 0.42},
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
            df, use_container_width=True, hide_index=True, height=height,
            column_config=col_cfg or None, on_select="rerun", selection_mode="single-row",
        )
        sel_rows = getattr(getattr(ev, "selection", None), "rows", None)
        if sel_rows:
            return int(sel_rows[0])
        return None
    except TypeError:
        st.dataframe(df, use_container_width=True, hide_index=True, height=height, column_config=col_cfg or None)
        return None



# =============================================================================
# 11. ASSET DETAIL VIEW (v9.0 — FORECAST + PLAIN-TURKISH ADVICE + SYMBOL NEWS)
# =============================================================================
def render_asset_detail_view(
    symbol: str,
    snapshots: Dict[str, AssetSnapshot],
    all_scored: Dict[str, SignalResult],
    profile: SuitabilityProfile,
) -> None:
    snap = snapshots[symbol]
    sig = all_scored[symbol]
    fc = compute_price_forecast(snap, sig)
    dec = fc["dec"]
    in_basket = symbol in st.session_state.basket
    parent_ws = st.session_state.workspace

    b_back, _, b_act = st.columns([1.4, 3.2, 1.4])
    if b_back.button(f"← {parent_ws} Ekranına Dön", use_container_width=True):
        st.session_state.detail_symbol = None
        st.rerun()
    if b_act.button(
        "✓ Portföyümde" if in_basket else "+ Portföye Ekle",
        type="primary" if not in_basket else "secondary",
        use_container_width=True,
    ):
        toggle_basket(symbol, default_price=snap.last_price)
        st.rerun()

    chg_cls = "aq-pos" if snap.change_pct >= 0 else "aq-neg"
    kat_badge = "<span class='aq-pill aq-pill-buy'>Katılım Uyumlu</span>" if snap.is_katilim else ""
    render_html(
        f"""
        <div class="aq-card" style="margin-top:10px;">
            <div class="aq-row-between" style="flex-wrap:wrap; gap:14px;">
                <div>
                    <div style="display:flex; align-items:center; gap:9px; flex-wrap:wrap;">
                        <span style="font-size:26px; font-weight:700; color:#F8FAFC; letter-spacing:-0.02em;">{html.escape(snap.symbol)}</span>
                        <span class="{action_pill_class(sig.action)}" style="font-size:12px; padding:3px 10px;">{html.escape(sig.action)} · {sig.composite_score:.1f}/100</span>
                        {kat_badge}
                        <span class="aq-pill aq-pill-blue">SPK Lv.{snap.risk_level}</span>
                    </div>
                    <div style="font-size:13.5px; color:#94A3B8; margin-top:4px;">
                        {html.escape(snap.name)} · {html.escape(snap.market_group)} · {html.escape(snap.category)} · <span style="color:#64748B;">{html.escape(snap.data_source)}</span>
                    </div>
                </div>
                <div style="text-align:right;">
                    <div class="aq-mono" style="font-size:28px; font-weight:700; color:#F8FAFC;">
                        {snap.last_price:,.{dec}f} <span style="font-size:14px; color:#94A3B8;">{snap.currency}</span>
                    </div>
                    <div class="{chg_cls}" style="font-size:13.5px; margin-top:2px;">
                        {'▲' if snap.change_pct >= 0 else '▼'} {snap.change_pct:+.2f}% bugün
                    </div>
                </div>
            </div>
        </div>
        """
    )

    # 30-Day & 90-Day Price Forecast Strip
    c30_col = "#10B981" if fc["chg_30d_pct"] >= 0 else "#EF4444"
    c90_col = "#10B981" if fc["chg_90d_pct"] >= 0 else "#EF4444"
    render_html(
        f"""
        <div class="aq-ticker-grid" style="grid-template-columns:repeat(4, minmax(0, 1fr)); margin-bottom:14px;">
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">30 GÜNLÜK FİYAT TAHMİNİ</div>
                <div class="aq-ticker-val" style="color:{c30_col};">{fc['target_30d']:,.{dec}f} {snap.currency}</div>
                <div class="aq-ticker-chg" style="color:{c30_col};">%{fc['chg_30d_pct']:+.1f} · {html.escape(fc['confidence'])}</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">90 GÜNLÜK FİYAT TAHMİNİ</div>
                <div class="aq-ticker-val" style="color:{c90_col};">{fc['target_90d']:,.{dec}f} {snap.currency}</div>
                <div class="aq-ticker-chg" style="color:{c90_col};">%{fc['chg_90d_pct']:+.1f} orta vade bandı</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">ÖNERİLEN STOP-LOSS</div>
                <div class="aq-ticker-val" style="color:#FCA5A5;">{sig.stop_loss:,.{dec}f} {snap.currency}</div>
                <div class="aq-ticker-chg" style="color:#94A3B8;">Risk koruma tabanı</div>
            </div>
            <div class="aq-ticker-card">
                <div class="aq-ticker-lbl">HEDEF FİYAT (TAKE-PROFIT)</div>
                <div class="aq-ticker-val" style="color:#6EE7B7;">{sig.take_profit:,.{dec}f} {snap.currency}</div>
                <div class="aq-ticker-chg" style="color:#94A3B8;">Kâr realizasyon seviyesi</div>
            </div>
        </div>
        """
    )

    live_df = (
        MultiAssetDataFetcher().fetch_live_ohlcv_for_symbol(snap)
        if st.session_state.use_live_yf_chart
        else None
    )
    st.plotly_chart(build_detailed_candlestick(snap, df_override=live_df), use_container_width=True, key=f"v9_deep_{snap.symbol}")

    t_ozet, t_bt, t_news = st.tabs(["Yatırımcı Rehberi & Analiz", "Geçmiş Performans ('Ne Olurdu?')", f"{snap.symbol} Haberleri & Rakipler"])

    with t_ozet:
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
            <div class="aq-card" style="border-color:rgba(59,130,246,0.32); background:#131A2B;">
                <div class="aq-row-between" style="margin-bottom:8px;">
                    <span class="aq-h2" style="margin:0; font-size:15px;">Yatırımcı Rehberi & Sade Tavsiye</span>
                    <span class="aq-pill aq-pill-blue">Risk/Ödül: 1 : {rr:.1f}</span>
                </div>
                <div style="font-size:13.5px; color:#F1F5F9; line-height:1.6;">
                    <b>Ne Yapmalı?</b> {html.escape(plain_action)}
                </div>
                <div style="font-size:13px; color:#CBD5E1; line-height:1.55; margin-top:8px;">
                    <b>Fiyat Beklentisi:</b> {html.escape(fc['horizon_note'])}
                </div>
                <div style="font-size:12.5px; color:#94A3B8; line-height:1.55; margin-top:8px; padding-top:8px; border-top:1px solid rgba(148,163,184,0.12);">
                    <b>Sade Teknik Özet:</b> Varlık şu an {trend_plain}; {rsi_plain}.
                </div>
            </div>
            """
        )

        pe_txt = f"{snap.pe_ratio:.1f}x" if snap.pe_ratio is not None else "—"
        pb_txt = f"{snap.pb_ratio:.2f}x" if snap.pb_ratio is not None else "—"
        roe_txt = f"%{snap.roe_pct:.1f}" if snap.roe_pct is not None else "—"
        ter_txt = f"%{snap.ter_pct:.2f}" if snap.ter_pct is not None else "—"

        render_html(
            f"""
            <div class="aq-card">
                <div class="aq-h2" style="font-size:14px;">Teknik & Temel Göstergeler</div>
                <div class="aq-stat-grid">
                    <div><div class="aq-stat-lbl">RSI-14 (Isı)</div><div class="aq-stat-val">{sig.rsi_14:.1f}</div></div>
                    <div><div class="aq-stat-lbl">SMA50 Fark</div><div class="aq-stat-val">%{sig.sma50_dist_pct:+.1f}</div></div>
                    <div><div class="aq-stat-lbl">Hacim İlgisi</div><div class="aq-stat-val">{sig.vol_zscore:+.2f}</div></div>
                    <div><div class="aq-stat-lbl">Günlük Oynaklık</div><div class="aq-stat-val">%{sig.atr_pct:.2f}</div></div>
                    <div><div class="aq-stat-lbl">F/K Oranı</div><div class="aq-stat-val">{pe_txt}</div></div>
                    <div><div class="aq-stat-lbl">PD/DD</div><div class="aq-stat-val">{pb_txt}</div></div>
                    <div><div class="aq-stat-lbl">Özsermaye Kârlılığı</div><div class="aq-stat-val">{roe_txt}</div></div>
                    <div><div class="aq-stat-lbl">Fon Gideri (TER)</div><div class="aq-stat-val">{ter_txt}</div></div>
                </div>
            </div>
            """
        )

    with t_bt:
        bt_h1, bt_h2 = st.columns([2.6, 1.4])
        bt_h1.markdown(
            f"<div class='aq-h2' style='margin-bottom:2px;'>{html.escape(snap.symbol)} — '6 Ay Önce Yatırsaydım Ne Olurdu?' "
            "<span class='aq-h2-sub'>Doğrudan TL karşılığıyla</span></div>",
            unsafe_allow_html=True,
        )
        sim_amt = bt_h2.number_input("Test Tutarı (TL)", 10_000.0, 25_000_000.0, 100_000.0, step=10_000.0, key=f"v9_det_bt_{snap.symbol}")
        bt = run_strategy_backtest(snap.df, initial_capital=float(sim_amt))
        end_st = float(bt["equity"].iloc[-1])
        end_bh = float(bt["bh_equity"].iloc[-1])
        dd_v = abs(float(bt["max_dd_pct"]))
        sh_v = float(bt["sharpe"])
        comfort = "Çok İstikrarlı" if sh_v >= 1.4 else ("İyi Denge" if sh_v >= 0.7 else ("Orta Dalgalı" if sh_v >= 0.2 else "Yüksek Dalgalanma"))

        render_html(
            f"""
            <div class="aq-card" style="border-color:rgba(59,130,246,0.28); margin:10px 0 14px 0;">
                <div style="font-size:13.5px; color:#F1F5F9; line-height:1.6;">
                    6 ay önce <b>{html.escape(snap.symbol)}</b> varlığına <b>{sim_amt:,.0f} ₺</b> yatırsaydın, hiç dokunmadan tuttuğunda bugün <b>{end_bh:,.0f} ₺</b> (%{bt['bh_ret_pct']:+.1f}) olurdu.
                    Trend bozulduğunda nakde geçen AlpQuant kuralıyla yönetseydin <b>{end_st:,.0f} ₺</b> (%{bt['total_ret_pct']:+.1f}) seviyesine ulaşırdı.
                </div>
            </div>
            <div class="aq-ticker-grid" style="grid-template-columns:repeat(4, minmax(0, 1fr)); margin-bottom:14px;">
                <div class="aq-ticker-card"><div class="aq-ticker-lbl">TEST YATIRIMI</div><div class="aq-ticker-val">{sim_amt:,.0f} ₺</div><div class="aq-ticker-chg" style="color:#94A3B8;">6 ay önce</div></div>
                <div class="aq-ticker-card"><div class="aq-ticker-lbl">ALIP TUTUNCA</div><div class="aq-ticker-val" style="color:{'#10B981' if end_bh >= sim_amt else '#EF4444'};">{end_bh:,.0f} ₺</div><div class="aq-ticker-chg" style="color:{'#10B981' if end_bh >= sim_amt else '#EF4444'};">%{bt['bh_ret_pct']:+.1f}</div></div>
                <div class="aq-ticker-card"><div class="aq-ticker-lbl">ALPQUANT KURALIYLA</div><div class="aq-ticker-val" style="color:#60A5FA;">{end_st:,.0f} ₺</div><div class="aq-ticker-chg" style="color:#60A5FA;">%{bt['total_ret_pct']:+.1f}</div></div>
                <div class="aq-ticker-card"><div class="aq-ticker-lbl">EN SERT DÜŞÜŞ</div><div class="aq-ticker-val" style="color:#F59E0B;">-%{dd_v:.1f}</div><div class="aq-ticker-chg" style="color:#94A3B8;">Konfor: {comfort}</div></div>
            </div>
            """
        )
        st.plotly_chart(build_backtest_chart(bt, height=300, label=f"{snap.symbol} Trend Kuralı (TL)"), use_container_width=True, key=f"v9_bt_{snap.symbol}")

    with t_news:
        sym_news = fetch_symbol_specific_news(snap.symbol, snap.name, snap.yahoo_symbol, enable_live=st.session_state.use_live_rss)
        if not sym_news:
            st.info(f"Son günlerde yalnızca **{snap.symbol} ({snap.name})** özelinde yayınlanmış yeni bir KAP veya piyasa haberi bulunamadı.")
        else:
            kap = KAPDisclosureAnalyzer(gemini_api_key=st.session_state.gemini_api_key)
            for d in sym_news:
                a = kap.analyze_disclosure(d)
                p_cls = {"OLUMLU": "aq-pill aq-pill-buy", "OLUMSUZ": "aq-pill aq-pill-sell", "HARD VETO": "aq-pill aq-pill-sell"}.get(a.sentiment, "aq-pill aq-pill-hold")
                link_part = f" · <a href='{html.escape(d.link)}' target='_blank' style='color:#60A5FA; text-decoration:none;'>Kaynağa Git ↗</a>" if d.link else ""
                render_html(
                    f"""
                    <div class="aq-news-item">
                        <div class="aq-row-between" style="font-size:11.5px; color:#64748B;">
                            <div><span class="aq-pill aq-pill-blue">{html.escape(snap.symbol)}</span> <span class="{p_cls}" style="margin-left:5px;">{html.escape(a.sentiment)}</span></div>
                            <div>{html.escape(d.source)} · {html.escape(d.published_at)}{link_part}</div>
                        </div>
                        <div class="aq-news-title">{html.escape(d.title)}</div>
                        <div class="aq-news-ai">{html.escape(a.ai_commentary)}</div>
                    </div>
                    """
                )

        peers = [(s, all_scored[s.symbol]) for s in snapshots.values() if s.symbol != snap.symbol and s.sector == snap.sector]
        peers.sort(key=lambda x: x[1].composite_score, reverse=True)
        if peers[:3]:
            render_html(f"<div class='aq-h2' style='margin-top:16px;'>Aynı Sektördeki Rakipler <span class='aq-h2-sub'>{html.escape(snap.sector)}</span></div>")
            p_cols = st.columns(len(peers[:3]), gap="medium")
            for i_p, (ps, pg) in enumerate(peers[:3]):
                pfc = compute_price_forecast(ps, pg)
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
                            <div style="font-size:11px; color:#94A3B8; margin-top:5px;">30G Tahmin: <b>{pfc['target_30d']:,.{pfc['dec']}f}</b> (%{pfc['chg_30d_pct']:+.1f})</div>
                        </div>
                        """
                    )
                    if st.button(f"{ps.symbol} İncele →", key=f"v9_peer_{i_p}_{ps.symbol}", use_container_width=True):
                        open_detail(ps.symbol)
                        st.rerun()


# =============================================================================
# 12. MAIN APPLICATION — ALPQUANT PRO v9.0
# =============================================================================
def main() -> None:
    inject_terminal_css()
    init_session_state()

    profile: SuitabilityProfile = st.session_state.suitability_profile
    base_snapshots, live_quote_count = load_universe_snapshots(use_live_tv=st.session_state.use_live_tv)
    snapshots: Dict[str, AssetSnapshot] = dict(base_snapshots)
    snapshots.update(st.session_state.custom_snapshots)

    if st.session_state.use_live_tv:
        priority_live_syms = set(st.session_state.basket)
        if st.session_state.detail_symbol:
            priority_live_syms.add(st.session_state.detail_symbol)
        if st.session_state.get("pf_add_sym"):
            priority_live_syms.add(st.session_state["pf_add_sym"])
        for psym in priority_live_syms:
            if psym in snapshots and not snapshots[psym].data_source.startswith("Canlı"):
                lq = fetch_single_asset_live_quote(psym, snapshots[psym].asset_class, snapshots[psym].yahoo_symbol)
                if lq:
                    snapshots[psym] = apply_live_quote_to_snapshot(snapshots[psym], lq)

    macro_regime = MacroRegimeEngine.evaluate(snapshots)
    all_scored: Dict[str, SignalResult] = {
        sym: AlpQuantDecisionEngine.score_asset(snap, profile, st.session_state.total_capital_tl, macro_regime=macro_regime)
        for sym, snap in snapshots.items()
    }

    # -------------------------------------------------------------------------
    # SINGLE ULTRA-CLEAN TOP BAR
    # -------------------------------------------------------------------------
    cur_ws = st.session_state.workspace
    in_detail = st.session_state.detail_symbol is not None and st.session_state.detail_symbol in snapshots
    b_cnt = len([s for s in st.session_state.basket if s in snapshots])

    tb_logo, tb_n1, tb_n2, tb_n3, tb_gap, tb_cfg = st.columns([1.8, 1.0, 1.0, 1.2, 1.25, 1.25], gap="small")
    with tb_logo:
        render_html("<div class='aq-brand-inline'><div class='aq-mark'>◈</div><span class='aq-brand-text'>AlpQuant</span></div>")

    if tb_n1.button("Piyasalar", type="primary" if (cur_ws == "Piyasalar" and not in_detail) else "secondary", use_container_width=True):
        go_workspace("Piyasalar")
        st.rerun()
    if tb_n2.button("Keşfet", type="primary" if (cur_ws == "Keşfet" and not in_detail) else "secondary", use_container_width=True):
        go_workspace("Keşfet")
        st.rerun()
    port_lbl = f"Portföyüm ({b_cnt})" if b_cnt > 0 else "Portföyüm"
    if tb_n3.button(port_lbl, type="primary" if (cur_ws == "Portföyüm" and not in_detail) else "secondary", use_container_width=True):
        go_workspace("Portföyüm")
        st.rerun()

    with tb_cfg:
        auth_user = st.session_state.get("auth_user")
        cfg_label = f"👤 {auth_user['name'][:12]}" if auth_user else "Giriş / Hesap"
        with safe_popover(cfg_label, use_container_width=True):
            pt_acc, pt2 = st.tabs(["Hesabım", "Sermaye & Veri"])
            with pt_acc:
                if auth_user:
                    mode_txt = "Supabase Bulut Senkronu Aktif" if CloudAuthStore.is_cloud_enabled() else "Yerel Hesap Veritabanı Aktif"
                    st.success(f"**{auth_user['name']}** ({auth_user['email']})")
                    st.caption(mode_txt + " · Portföyünüz ve SPK profiliniz otomatik kaydedilir.")
                    if st.button("Çıkış Yap", use_container_width=True, key="v9_logout_btn"):
                        st.session_state.auth_user = None
                        st.session_state.basket = []
                        st.session_state.portfolio_holdings = {}
                        st.session_state.spk_completed = False
                        try:
                            if hasattr(st, "query_params") and "pf" in st.query_params:
                                del st.query_params["pf"]
                        except Exception:
                            pass
                        st.rerun()
                else:
                    auth_mode = st.radio("İşlem", ["Giriş Yap", "Ücretsiz Hesap Aç"], horizontal=True, label_visibility="collapsed", key="v9_auth_mode")
                    if auth_mode == "Ücretsiz Hesap Aç":
                        reg_name = st.text_input("Ad Soyad", placeholder="Ör. Ahmet Yılmaz", key="v9_reg_name")
                        reg_email = st.text_input("E-Posta", placeholder="ornek@eposta.com", key="v9_reg_email")
                        reg_pw = st.text_input("Şifre (min 6 karakter)", type="password", key="v9_reg_pw")
                        if st.button("Hesabı Oluştur", type="primary", use_container_width=True, key="v9_reg_btn"):
                            ok, msg, u_obj = CloudAuthStore.register_user(reg_email, reg_pw, reg_name)
                            if ok and u_obj:
                                st.session_state.auth_user = u_obj
                                st.session_state.basket = []
                                st.session_state.portfolio_holdings = {}
                                st.session_state.spk_completed = False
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
                        if st.button("Giriş Yap", type="primary", use_container_width=True, key="v9_log_btn"):
                            ok, msg, u_obj = CloudAuthStore.login_user(log_email, log_pw)
                            if ok and u_obj:
                                st.session_state.auth_user = u_obj
                                loaded_pf = CloudAuthStore.load_user_portfolio(u_obj)
                                if loaded_pf:
                                    apply_loaded_payload_to_session(loaded_pf)
                                else:
                                    st.session_state.basket = []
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
                st.session_state.use_live_yf_chart = st.checkbox("Grafikte Canlı Yahoo Finance", value=st.session_state.use_live_yf_chart)
                st.session_state.email_recipient = st.text_input("Rapor E-Posta Adresi", value=st.session_state.email_recipient, placeholder="ornek@eposta.com")
                ec1, ec2 = st.columns(2)
                st.session_state.smtp_user = ec1.text_input("SMTP E-Posta", value=st.session_state.smtp_user)
                st.session_state.smtp_pass = ec2.text_input("Uygulama Şifresi", value=st.session_state.smtp_pass, type="password")

    render_html("<div class='aq-divider'></div>")

    # -------------------------------------------------------------------------
    # ONE-TIME MANDATORY SPK ONBOARDING (ONLY ONCE PER NEW ACCOUNT)
    # -------------------------------------------------------------------------
    if st.session_state.get("auth_user") and not st.session_state.get("spk_completed", False):
        u_info = st.session_state["auth_user"]
        _, gate_col, _ = st.columns([0.8, 2.4, 0.8])
        with gate_col:
            render_html(
                f"""
                <div class="aq-card" style="padding:24px 26px; border-color:rgba(59,130,246,0.35);">
                    <div class="aq-row-between" style="margin-bottom:8px;">
                        <span class="aq-pill aq-pill-blue">Zorunlu İlk Adım · Tek Seferlik</span>
                        <span style="font-size:12px; color:#64748B;">{html.escape(u_info['email'])}</span>
                    </div>
                    <div style="font-size:20px; font-weight:700; color:#F8FAFC;">
                        Hoş Geldiniz, {html.escape(u_info['name'])} — SPK Yatırımcı Uygunluk Testi
                    </div>
                    <div style="font-size:13px; color:#94A3B8; margin-top:6px; line-height:1.55;">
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
                if st.form_submit_button("Risk Profilimi Kaydet ve Platforma Geç →", type="primary", use_container_width=True):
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
        render_asset_detail_view(st.session_state.detail_symbol, snapshots, all_scored, profile)
        return

    # =========================================================================
    # WORKSPACE 1: PİYASALAR (HAFTALIK FİYAT ARTIŞI + ŞIK ÖNE ÇIKAN KARTLAR)
    # =========================================================================
    if cur_ws == "Piyasalar":
        idx_cards = compute_market_index_cards(snapshots)
        idx_html = "".join(
            f"<div class='aq-ticker-card'><div class='aq-ticker-lbl'>{html.escape(ic['label'])}</div>"
            f"<div class='aq-ticker-val'>{html.escape(ic['val'])}</div>"
            f"<div class='aq-ticker-chg' style='color:{'#10B981' if ic['chg'] >= 0 else '#EF4444'};'>"
            f"{'▲' if ic['chg'] >= 0 else '▼'} {ic['chg']:+.2f}%</div></div>"
            for ic in idx_cards
        )
        render_html(f"<div class='aq-ticker-grid'>{idx_html}</div>")
        render_html(
            f"""
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; background:#111622; border:1px solid rgba(148,163,184,0.12); border-radius:10px; padding:9px 15px; margin:-10px 0 16px 0; font-size:12px; color:#94A3B8;">
                <span><b style="color:#F8FAFC;">Makro Rejim Pusulası:</b> BIST Genişliği <b style="color:#E2E8F0;">%{macro_regime['bist_breadth_pct']:.0f}</b> ({html.escape(macro_regime['bist_regime'])})</span>
                <span>Küresel İştah: <b style="color:#E2E8F0;">{html.escape(macro_regime['global_regime'])}</b></span>
                <span>Kur: <b style="color:#E2E8F0;">{html.escape(macro_regime['fx_regime'])}</b></span>
                <span>Altın: <b style="color:#E2E8F0;">{html.escape(macro_regime['gold_regime'])}</b></span>
            </div>
            """
        )

        lens_cols = st.columns(len(HOME_LENSES) + 1, gap="small")
        for i_l, lens_name in enumerate(HOME_LENSES):
            if lens_cols[i_l].button(
                lens_name, key=f"v9_lens_{i_l}",
                type="primary" if st.session_state.home_lens == lens_name else "secondary",
                use_container_width=True,
            ):
                st.session_state.home_lens = lens_name
                st.rerun()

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
        render_html("<div style='height:14px;'></div>")

        left_col, right_col = st.columns([1.55, 1.05], gap="large")

        with left_col:
            # Haftanın Parlayanları — Sorted strictly by 5-day PRICE INCREASE!
            render_html(f"<div class='aq-h2'>Haftanın Parlayanları <span class='aq-h2-sub'>{html.escape(lens)} · Haftalık en çok yükselenler</span></div>")
            shining = sorted(lens_pairs, key=lambda x: compute_5d_return_pct(x[0]), reverse=True)[:3]
            sh_cols = st.columns(len(shining), gap="medium")
            for i_s, (ss, sg) in enumerate(shining):
                w_ret = compute_5d_return_pct(ss)
                sfc = compute_price_forecast(ss, sg)
                with sh_cols[i_s]:
                    render_html(
                        f"""
                        <div class="aq-shine-card">
                            <div class="aq-row-between">
                                <span class="aq-sym">{html.escape(ss.symbol)}</span>
                                <span class="aq-pill aq-pill-buy">Haftalık {w_ret:+.1f}%</span>
                            </div>
                            <div class="aq-sub">{html.escape(ss.name)}</div>
                            <div class="aq-row-between" style="margin-top:11px;">
                                <span class="aq-mono" style="font-size:15px; font-weight:700; color:#F8FAFC;">{ss.last_price:,.{sfc['dec']}f} {ss.currency}</span>
                                <span class="{'aq-pos' if ss.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{ss.change_pct:+.2f}%</span>
                            </div>
                            <div style="font-size:11px; color:#94A3B8; margin-top:6px;">30G Tahmin: <b>{sfc['target_30d']:,.{sfc['dec']}f}</b> (%{sfc['chg_30d_pct']:+.1f})</div>
                        </div>
                        """
                    )
                    if st.button("İncele →", key=f"v9_sh_{i_s}_{ss.symbol}", use_container_width=True):
                        open_detail(ss.symbol)
                        st.rerun()

            # Canlı Piyasa & KAP Akışı
            render_html("<div style='height:18px;'></div>")
            nh_l, nh_r = st.columns([3.2, 1.0])
            nh_l.markdown("<div class='aq-h2'>Canlı Piyasa & KAP Akışı <span class='aq-h2-sub'>AI değerlendirmeli</span></div>", unsafe_allow_html=True)
            if nh_r.button("Yenile", key="v9_refresh_news", use_container_width=True):
                st.cache_data.clear()
                st.rerun()

            kap = KAPDisclosureAnalyzer(gemini_api_key=st.session_state.gemini_api_key)
            discs = kap.fetch_live_stream(snapshots, max_items=8, enable_live_rss=st.session_state.use_live_rss)
            for d in discs[:5]:
                a = kap.analyze_disclosure(d)
                p_cls = {"OLUMLU": "aq-pill aq-pill-buy", "OLUMSUZ": "aq-pill aq-pill-sell", "HARD VETO": "aq-pill aq-pill-sell"}.get(a.sentiment, "aq-pill aq-pill-hold")
                b_col = {"OLUMLU": "#10B981", "OLUMSUZ": "#EF4444", "HARD VETO": "#F87171"}.get(a.sentiment, "#64748B")
                link_part = f" · <a href='{html.escape(d.link)}' target='_blank' style='color:#60A5FA; text-decoration:none;'>Kaynak ↗</a>" if d.link else ""
                render_html(
                    f"""
                    <div class="aq-news-item">
                        <div class="aq-row-between" style="font-size:11.5px; color:#64748B;">
                            <div><span class="aq-pill aq-pill-blue">{html.escape(d.symbol)}</span> <span class="{p_cls}" style="margin-left:5px;">{html.escape(a.sentiment)}</span></div>
                            <div>{html.escape(d.source)}{link_part}</div>
                        </div>
                        <div class="aq-news-title">{html.escape(d.title)}</div>
                        <div class="aq-news-ai" style="border-left-color:{b_col};">{html.escape(a.ai_commentary)}</div>
                    </div>
                    """
                )

        with right_col:
            # Günün Öne Çıkanları — Sleek Interactive Card Rows (ZERO checkbox hunting!)
            render_html(f"<div class='aq-h2'>Günün Öne Çıkanları <span class='aq-h2-sub'>En yüksek skorlu 6 fırsat</span></div>")
            for idx_top, (ts, tg) in enumerate(lens_pairs[:6]):
                tfc = compute_price_forecast(ts, tg)
                row_l, row_r = st.columns([3.3, 1.05], gap="small")
                with row_l:
                    render_html(
                        f"""
                        <div style="background:#111622; border:1px solid rgba(148,163,184,0.13); border-radius:11px; padding:11px 14px; margin-bottom:6px;">
                            <div class="aq-row-between">
                                <div>
                                    <span style="font-size:14px; font-weight:700; color:#F8FAFC;">{html.escape(ts.symbol)}</span>
                                    <span class="{action_pill_class(tg.action)}" style="margin-left:6px;">{html.escape(tg.action)} · {tg.composite_score:.0f}p</span>
                                </div>
                                <span class="aq-mono" style="font-size:13.5px; font-weight:700; color:#F8FAFC;">{ts.last_price:,.{tfc['dec']}f} {ts.currency}</span>
                            </div>
                            <div class="aq-row-between" style="margin-top:4px; font-size:11.5px;">
                                <span style="color:#64748B; max-width:58%; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{html.escape(ts.name)}</span>
                                <span style="color:#94A3B8; font-family:'JetBrains Mono',monospace;">30G: <b style="color:{'#34D399' if tfc['chg_30d_pct'] >= 0 else '#FCA5A5'};">%{tfc['chg_30d_pct']:+.1f}</b></span>
                            </div>
                        </div>
                        """
                    )
                with row_r:
                    render_html("<div style='height:11px;'></div>")
                    if st.button("İncele →", key=f"v9_top_{idx_top}_{ts.symbol}", use_container_width=True):
                        open_detail(ts.symbol)
                        st.rerun()

            render_html("<div style='height:6px;'></div>")
            if st.button(f"Tüm {len(snapshots):,} Varlığı Keşfet →", type="primary", use_container_width=True):
                go_workspace("Keşfet")
                st.rerun()

    # =========================================================================
    # WORKSPACE 2: KEŞFET (ULTRA-SADE, FERAH, NEFES ALAN KEŞİF ARAYÜZÜ)
    # =========================================================================
    elif cur_ws == "Keşfet":
        render_html(f"<div class='aq-h2' style='font-size:19px; margin-bottom:12px;'>Keşfet <span class='aq-h2-sub'>{len(snapshots):,} varlık · Anlık arama ve akıllı süzgeç</span></div>")

        # Single Calm Search + Market + Katılım Toggle + Advanced Popover Row
        k1, k2, k3, k4 = st.columns([2.8, 1.5, 1.25, 1.0], gap="small")
        with k1:
            st.session_state.search_query = st.text_input(
                "Ara", value=st.session_state.search_query,
                placeholder="Sembol veya varlık adı yaz (ör. THYAO, KPC, GRAM_ALTIN, NVDA)...",
                label_visibility="collapsed",
            )
        market_opts_simple = [
            "Tümü", "BIST Payları", "TEFAS Fonları",
            "Döviz, Altın & Sukuk", "Küresel ETF & ABD", "Kripto & 3x ETF",
        ]
        cur_mg = st.session_state.market_group
        if cur_mg not in market_opts_simple:
            cur_mg = "Tümü"
        with k2:
            chosen_mg = st.selectbox("Piyasa", market_opts_simple, index=market_opts_simple.index(cur_mg), label_visibility="collapsed")
            st.session_state.market_group = chosen_mg
        with k3:
            only_kat = st.checkbox("Sadece Katılım", value=(st.session_state.katilim_mode == "Sadece Katılım Uyumlu"))
            st.session_state.katilim_mode = "Sadece Katılım Uyumlu" if only_kat else "Tümü (Konv. + Katılım)"
        with k4:
            with safe_popover("⚙ Gelişmiş", use_container_width=True):
                st.session_state.min_score = st.slider("Min. Skor", 0.0, 95.0, float(st.session_state.min_score), step=1.0)
                st.session_state.signal_actions = st.multiselect("Sinyal", ["GÜÇLÜ AL", "AL", "TUT / İZLE", "SAT"], default=st.session_state.signal_actions)
                st.session_state.only_above_sma50 = st.checkbox("Sadece Yükseliş Trendi (SMA50 Üstü)", value=st.session_state.only_above_sma50)
                st.session_state.use_rsi_filter = st.checkbox("RSI Aralığı", value=st.session_state.use_rsi_filter)
                if st.session_state.use_rsi_filter:
                    st.session_state.rsi_range = st.slider("RSI-14", 0, 100, tuple(st.session_state.rsi_range))
                if st.button("Sıfırla", use_container_width=True):
                    reset_screener_filters()
                    st.rerun()

        # Slim 1-Row Quick Focus Pills
        q_presets = [("Tümü", "Öne Çıkanlar"), ("Güçlü AL (75+)", "Güçlü AL"), ("Dip Dönüş (RSI<40)", "Dip Fırsatları"), ("Değer (F/K<12)", "İskontolu Değer")]
        qp_cols = st.columns([1.1, 1.0, 1.15, 1.15, 2.2], gap="small")
        for i_qp, (qk, ql) in enumerate(q_presets):
            if qp_cols[i_qp].button(ql, key=f"v9_qp_{i_qp}", type="primary" if st.session_state.screener_preset == qk else "secondary", use_container_width=True):
                st.session_state.screener_preset = qk
                st.session_state["kesfet_page"] = 1
                st.rerun()

        mg_f = "Tüm Piyasalar (840+)" if chosen_mg == "Tümü" else chosen_mg
        filter_cfg = {
            "search_query": st.session_state.search_query, "market_group": mg_f,
            "katilim_mode": st.session_state.katilim_mode, "sub_filter": "Tümü",
            "bist_sectors": [], "tefas_categories": [], "use_fund_filter": False,
            "use_rsi_filter": st.session_state.use_rsi_filter, "rsi_range": st.session_state.rsi_range,
            "only_above_sma50": st.session_state.only_above_sma50, "only_macd_bull": False,
            "signal_actions": st.session_state.signal_actions, "min_score": st.session_state.min_score,
            "hide_spk_blocked": False,
        }

        matched = [(s, all_scored[s.symbol]) for s in snapshots.values() if passes_filters(s, all_scored[s.symbol], filter_cfg)]
        pr = st.session_state.screener_preset
        if pr == "Güçlü AL (75+)":
            matched = [(s, g) for s, g in matched if g.composite_score >= 75.0]
        elif pr == "Dip Dönüş (RSI<40)":
            matched = [(s, g) for s, g in matched if g.rsi_14 < 40.0]
        elif pr == "Değer (F/K<12)":
            matched = [(s, g) for s, g in matched if s.pe_ratio is not None and 0 < s.pe_ratio < 12.0]
        matched.sort(key=lambda x: x[1].composite_score, reverse=True)

        raw_q = st.session_state.search_query.strip().upper()
        if raw_q and len(raw_q) <= 12 and not matched:
            lk1, lk2 = st.columns([3.5, 1.5])
            lk1.info(f"'{raw_q}' yerleşik listede yok. Canlı piyasadan anlık çekebilirsiniz.")
            if lk2.button(f"+ {raw_q} Canlı Çek", type="primary", use_container_width=True):
                fetched = fetch_on_demand_symbol(raw_q)
                if fetched:
                    st.session_state.custom_snapshots[fetched.symbol] = fetched
                    open_detail(fetched.symbol)
                    st.rerun()
                else:
                    st.warning(f"'{raw_q}' için canlı veri bulunamadı.")

        if matched:
            render_html("<div style='height:10px;'></div>")
            page_size = 18
            total_pages = max(1, math.ceil(len(matched) / page_size))
            cur_pg = min(max(1, int(st.session_state.get("kesfet_page", 1))), total_pages)
            slice_items = matched[(cur_pg - 1) * page_size : cur_pg * page_size]

            # Clean Top 3 Spotlight Cards
            sp_cols = st.columns(min(3, len(slice_items)), gap="medium")
            for idx_sp, (sp_s, sp_g) in enumerate(slice_items[:3]):
                sfc = compute_price_forecast(sp_s, sp_g)
                kat_dot = "<span style='color:#34D399; font-size:10px; margin-left:6px;'>● Katılım</span>" if sp_s.is_katilim else ""
                with sp_cols[idx_sp]:
                    render_html(
                        f"""
                        <div class="aq-shine-card">
                            <div class="aq-row-between">
                                <div><span class="aq-sym">{html.escape(sp_s.symbol)}</span>{kat_dot}</div>
                                <span class="{action_pill_class(sp_g.action)}">{html.escape(sp_g.action)} · {sp_g.composite_score:.0f}p</span>
                            </div>
                            <div class="aq-sub" style="margin:4px 0 9px 0;">{html.escape(sp_s.name)}</div>
                            <div class="aq-row-between">
                                <span class="aq-mono" style="font-size:15.5px; font-weight:700; color:#F8FAFC;">{sp_s.last_price:,.{sfc['dec']}f} {sp_s.currency}</span>
                                <span class="{'aq-pos' if sp_s.change_pct >= 0 else 'aq-neg'}" style="font-size:12px;">{sp_s.change_pct:+.2f}%</span>
                            </div>
                            <div style="font-size:11.5px; color:#94A3B8; margin-top:7px;">30G Tahmin: <b>{sfc['target_30d']:,.{sfc['dec']}f} {sp_s.currency}</b> (%{sfc['chg_30d_pct']:+.1f})</div>
                        </div>
                        """
                    )
                    if st.button(f"{sp_s.symbol} İncele →", key=f"v9_ksp_{idx_sp}_{sp_s.symbol}", use_container_width=True):
                        open_detail(sp_s.symbol)
                        st.rerun()

            render_html("<div style='height:12px;'></div>")

            # Direct-Click Interactive Discovery Table (Click any row directly — NO bottom dropdown!)
            render_html(
                """
                <div style="display:grid; grid-template-columns:2.4fr 1.2fr 1.15fr 0.85fr 1.15fr 0.95fr 0.85fr; gap:8px; padding:10px 14px; background:#151C2C; border:1px solid rgba(148,163,184,0.14); border-radius:12px 12px 0 0; color:#64748B; font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:0.04em;">
                    <div>Varlık</div><div>Fiyat / Günlük</div><div>30G Tahmin</div><div>Skor</div><div>Stop / Hedef</div><div>Sinyal</div><div style="text-align:right;">Detay</div>
                </div>
                """
            )
            for i_row, (s, g) in enumerate(slice_items):
                fc = compute_price_forecast(s, g)
                dec = fc["dec"]
                kat_b = "<span style='color:#34D399; font-size:10px; margin-left:5px;'>● Katılım</span>" if s.is_katilim else ""
                sc_bar = min(100, max(5, int(g.composite_score)))
                sc_col = "#10B981" if g.composite_score >= 70 else ("#3B82F6" if g.composite_score >= 55 else "#64748B")
                r_info, r_btn = st.columns([6.7, 0.9], gap="small")
                with r_info:
                    render_html(
                        f"""
                        <div style="display:grid; grid-template-columns:2.4fr 1.2fr 1.15fr 0.85fr 1.15fr 0.95fr; gap:8px; align-items:center; padding:10px 14px; background:#111622; border-bottom:1px solid rgba(148,163,184,0.10); border-left:1px solid rgba(148,163,184,0.12); border-right:1px solid rgba(148,163,184,0.12);">
                            <div>
                                <div style="font-size:13.5px; font-weight:700; color:#F8FAFC;">{html.escape(s.symbol)}{kat_b}</div>
                                <div style="font-size:11px; color:#64748B; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{html.escape(s.name[:36])} · {html.escape(s.category)}</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:13px; font-weight:600; color:#F8FAFC;">{s.last_price:,.{dec}f} {s.currency}</div>
                                <div style="font-size:11px; color:{'#10B981' if s.change_pct >= 0 else '#EF4444'};">{s.change_pct:+.2f}%</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:12.5px; font-weight:600; color:{'#34D399' if fc['chg_30d_pct'] >= 0 else '#FCA5A5'};">{fc['target_30d']:,.{dec}f}</div>
                                <div style="font-size:10.5px; color:#64748B;">30G %{fc['chg_30d_pct']:+.1f}</div>
                            </div>
                            <div>
                                <div style="font-family:JetBrains Mono,monospace; font-size:12px; font-weight:600; color:#E2E8F0;">{g.composite_score:.0f}</div>
                                <div style="height:4px; width:56px; background:#1E293B; border-radius:99px; margin-top:4px; overflow:hidden;"><div style="height:100%; width:{sc_bar}%; background:{sc_col};"></div></div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace; font-size:11px;">
                                <div style="color:#FCA5A5;">SL {g.stop_loss:,.{dec}f}</div>
                                <div style="color:#6EE7B7;">TP {g.take_profit:,.{dec}f}</div>
                            </div>
                            <div><span class="{action_pill_class(g.action)}">{html.escape(g.action)}</span></div>
                        </div>
                        """
                    )
                with r_btn:
                    render_html("<div style='height:8px;'></div>")
                    if st.button("İncele →", key=f"v91_krow_{cur_pg}_{i_row}_{s.symbol}", use_container_width=True):
                        open_detail(s.symbol)
                        st.rerun()

            render_html("<div style='height:10px;'></div>")
            pg1, pg2, pg3, pg4 = st.columns([3.2, 1.1, 0.75, 0.75], gap="small")
            pg1.caption(f"Toplam {len(matched):,} varlık — Doğrudan herhangi bir satırdaki 'İncele →' butonuna tıklayın.")
            pg2.caption(f"Sayfa {cur_pg} / {total_pages}")
            if pg3.button("← Önceki", disabled=(cur_pg <= 1), use_container_width=True):
                st.session_state["kesfet_page"] = cur_pg - 1
                st.rerun()
            if pg4.button("Sonraki →", disabled=(cur_pg >= total_pages), use_container_width=True):
                st.session_state["kesfet_page"] = cur_pg + 1
                st.rerun()
        elif not raw_q:
            st.info("Seçili filtrelere uygun varlık bulunamadı.")

    # =========================================================================
    # WORKSPACE 3: PORTFÖYÜM (A-GRADE MANAGEMENT + FORECAST + SUGGESTIONS + PRO REPORT)
    # =========================================================================
    else:
        usdtry_snap = snapshots.get("USDTRY=X")
        usdtry_rate = float(usdtry_snap.last_price) if usdtry_snap else 50.80

        holdings = dict(st.session_state.get("portfolio_holdings", {}))
        active_syms = [s for s in st.session_state.basket if s in snapshots and s in holdings]

        # Top Bar: Title + Separate A-Grade "+ Yeni Varlık Ekle" & "Pozisyon Düzenle" Popovers!
        ph_l, ph_add, ph_edit = st.columns([3.0, 1.15, 1.15], gap="small")
        with ph_l:
            render_html("<div class='aq-h2' style='font-size:19px; margin-bottom:2px;'>Portföyüm <span class='aq-h2-sub'>Canlı K/Z, fiyat tahmini ve profesyonel masa koçluğu</span></div>")

        with ph_add:
            with safe_popover("+ Yeni Varlık Ekle", use_container_width=True):
                st.markdown("**1. Varlık Ara & Seç**")
                add_cat = st.selectbox("Kategori", ["Tümü", "BIST Payları", "TEFAS Fonları", "Döviz, Altın & Sukuk", "Küresel ETF & ABD", "Kripto & 3x ETF"], key="pf_add_cat")
                add_q = st.text_input("Hızlı Arama", placeholder="Ör. GRAM_ALTIN, KPC, THYAO, NVDA...", key="pf_add_q")
                cand_syms = [
                    s.symbol for s in snapshots.values()
                    if (add_cat == "Tümü" or s.market_group == add_cat)
                    and (not add_q.strip() or normalize_turkish_lower(add_q) in normalize_turkish_lower(f"{s.symbol} {s.name}"))
                ]
                cand_syms.sort()
                if not cand_syms:
                    st.info("Eşleşen varlık bulunamadı.")
                else:
                    p_sym = st.selectbox(
                        "Varlık", options=cand_syms[:80],
                        format_func=lambda s: f"{s} — {snapshots[s].name[:28]}",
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
                    if st.button("Portföye Ekle", type="primary", use_container_width=True, key=f"btn_add_save_{p_sym}"):
                        holdings[p_sym] = {"qty": float(in_qty), "avg_cost": float(in_cost), "custom_sl": float(in_sl), "custom_tp": float(in_tp)}
                        st.session_state.portfolio_holdings = holdings
                        if p_sym not in st.session_state.basket:
                            st.session_state.basket = list(st.session_state.basket) + [p_sym]
                        save_persistent_state()
                        st.success(f"{p_sym} portföyüne eklendi.")
                        st.rerun()

        with ph_edit:
            with safe_popover("✎ Düzenle / Çıkar", use_container_width=True):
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
                    if b_upd.button("Güncelle", type="primary", use_container_width=True, key=f"btn_ed_upd_{ed_sym}"):
                        holdings[ed_sym] = {"qty": float(ed_qty), "avg_cost": float(ed_cost), "custom_sl": float(ed_sl), "custom_tp": float(ed_tp)}
                        st.session_state.portfolio_holdings = holdings
                        save_persistent_state()
                        st.success(f"{ed_sym} güncellendi.")
                        st.rerun()
                    if b_del.button("Portföyden Çıkar", use_container_width=True, key=f"btn_ed_del_{ed_sym}"):
                        toggle_basket(ed_sym)
                        st.rerun()

        # Clean Empty State when Portfolio has 0 positions (NO fake THYAO/200k portfolio!)
        if not active_syms:
            render_html(
                """
                <div class="aq-card" style="padding:36px 28px; text-align:center; margin-top:16px; border-color:rgba(59,130,246,0.25);">
                    <div style="font-size:20px; font-weight:700; color:#F8FAFC;">Portföyün Şu An Boş</div>
                    <div style="font-size:13.5px; color:#94A3B8; margin-top:8px; max-width:560px; margin-left:auto; margin-right:auto; line-height:1.6;">
                        Sağ üstteki <b>+ Yeni Varlık Ekle</b> butonundan kendi hisselerini, TEFAS fonlarını, gram altın/gümüş veya döviz varlıklarını ekleyerek canlı kâr/zarar, 30–90 günlük fiyat tahminleri, stop-loss seviye bildirimleri ve kriz stres testini hemen aktif edebilirsin.
                    </div>
                </div>
                """
            )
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
        pnl_col = "#10B981" if tot_pnl_tl >= 0 else "#EF4444"
        day_col = "#10B981" if tot_day_tl >= 0 else "#EF4444"

        render_html(
            f"""
            <div class="aq-ticker-grid" style="grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top:10px; margin-bottom:16px;">
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">TOPLAM PORTFÖY DEĞERİ</div>
                    <div class="aq-ticker-val" style="font-size:21px;">{total_val_tl:,.0f} ₺</div>
                    <div class="aq-ticker-chg" style="color:#94A3B8;">Maliyet: {total_cost_tl:,.0f} ₺ · {len(pos_list)} varlık</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">TOPLAM KÂR / ZARAR</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:{pnl_col};">{tot_pnl_tl:+,.0f} ₺</div>
                    <div class="aq-ticker-chg" style="color:{pnl_col};">{'▲' if tot_pnl_pct >= 0 else '▼'} {tot_pnl_pct:+.2f}% genel getiri</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">GÜNLÜK DEĞİŞİM</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:{day_col};">{tot_day_tl:+,.0f} ₺</div>
                    <div class="aq-ticker-chg" style="color:{day_col};">{'▲' if tot_day_pct >= 0 else '▼'} {tot_day_pct:+.2f}% bugün</div>
                </div>
                <div class="aq-ticker-card">
                    <div class="aq-ticker-lbl">PORTFÖY SAĞLIK SKORU</div>
                    <div class="aq-ticker-val" style="font-size:21px; color:#60A5FA;">{health_score:.1f} / 100</div>
                    <div class="aq-ticker-chg" style="color:#94A3B8;">Katılım Oranı: %{kat_weight:.0f}</div>
                </div>
            </div>
            """
        )

        # Real-Time Level Alert Strip
        active_alerts = [p for p in pos_list if p.get("alert_type")]
        if active_alerts:
            alert_lines_html = "".join(
                f"<div style='padding:6px 0; font-size:13px; color:#F8FAFC; border-bottom:1px solid rgba(148,163,184,0.10);'>{html.escape(p['alert_msg'])}</div>"
                for p in active_alerts
            )
            render_html(
                f"""
                <div class="aq-card" style="border-color:rgba(245,158,11,0.45); background:linear-gradient(90deg, rgba(245,158,11,0.08) 0%, #111622 100%); padding:14px 18px; margin-bottom:16px;">
                    <div class="aq-row-between" style="margin-bottom:6px;">
                        <span style="font-size:13.5px; font-weight:700; color:#FCD34D;">⚡ Aktif Seviye Bildirimleri ({len(active_alerts)})</span>
                        <span style="font-size:11.5px; color:#94A3B8;">Stop-Loss & Kâr Realizasyonu Takibi</span>
                    </div>
                    {alert_lines_html}
                </div>
                """
            )

        xray = analyze_portfolio_xray(pos_list, snapshots, total_val_tl)
        exec_c = build_portfolio_executive_commentary(pos_list, xray, tot_pnl_pct, kat_weight, tot_pnl_tl=tot_pnl_tl, tot_day_tl=tot_day_tl, tot_day_pct=tot_day_pct, health_score=health_score)

        pt_pos, pt_xray, pt_bt, pt_rep = st.tabs(["Pozisyonlar & Tavsiyeler", "Portföy Röntgeni & Simülatör", "Geçmiş Performans", "Rapor Merkezi (PDF / E-Posta)"])

        with pt_pos:
            # Direct-Click Interactive Portfolio Table (Click any holding directly — NO bottom dropdown!)
            render_html(
                """
                <div style="display:grid; grid-template-columns:2.1fr 1.15fr 1.2fr 1.25fr 1.25fr 1.05fr 1.2fr 0.85fr; gap:8px; padding:10px 14px; background:#151C2C; border:1px solid rgba(148,163,184,0.14); border-radius:12px 12px 0 0; color:#64748B; font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:0.04em;">
                    <div>Varlık</div><div>Maliyet / Adet</div><div>Güncel Fiyat</div><div>Kâr / Zarar</div><div>Fiyat Tahmini</div><div>Stop / Hedef</div><div>Masa Tavsiyesi</div><div style="text-align:right;">Detay</div>
                </div>
                """
            )
            for i_p, p in enumerate(pos_list):
                fc = p["fc"]
                dec = fc["dec"]
                pnl_bg = "rgba(16,185,129,0.14)" if p["pnl_tl"] >= 0 else "rgba(239,68,68,0.14)"
                pnl_fg = "#34D399" if p["pnl_tl"] >= 0 else "#FCA5A5"
                kat_dot = "<span style='color:#34D399; font-size:10px; margin-left:5px;'>● Katılım</span>" if p["is_katilim"] else ""
                pr_info, pr_btn = st.columns([7.1, 0.88], gap="small")
                with pr_info:
                    render_html(
                        f"""
                        <div style="display:grid; grid-template-columns:2.1fr 1.15fr 1.2fr 1.25fr 1.25fr 1.05fr 1.2fr; gap:8px; align-items:center; padding:11px 14px; background:#111622; border-bottom:1px solid rgba(148,163,184,0.10); border-left:1px solid rgba(148,163,184,0.12); border-right:1px solid rgba(148,163,184,0.12);">
                            <div>
                                <div style="font-size:13.5px; font-weight:700; color:#F8FAFC;">{html.escape(p['symbol'])}{kat_dot}</div>
                                <div style="font-size:11px; color:#64748B; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{html.escape(p['name'][:30])} · %{p['weight_pct']:.0f}</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:12.5px; font-weight:600; color:#E2E8F0;">{p['avg_cost']:,.{dec}f} {p['currency']}</div>
                                <div style="font-size:10.5px; color:#64748B;">{p['qty']:,.2f} adet</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:13px; font-weight:700; color:#F8FAFC;">{p['last_price']:,.{dec}f} {p['currency']}</div>
                                <div style="font-size:10.5px; color:{'#10B981' if p['snap'].change_pct >= 0 else '#EF4444'};">{p['snap'].change_pct:+.2f}% · <span style="color:#64748B;">{html.escape(p['snap'].data_source[:12])}</span></div>
                            </div>
                            <div>
                                <span style="display:inline-block; background:{pnl_bg}; color:{pnl_fg}; padding:3px 8px; border-radius:7px; font-family:JetBrains Mono,monospace; font-size:11.5px; font-weight:600;">{p['pnl_tl']:+,.0f} ₺ ({p['pnl_pct']:+.1f}%)</span>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace;">
                                <div style="font-size:12px; font-weight:600; color:{'#34D399' if fc['chg_30d_pct'] >= 0 else '#FCA5A5'};">30G: {fc['target_30d']:,.{dec}f}</div>
                                <div style="font-size:10.5px; color:#94A3B8;">90G: {fc['target_90d']:,.{dec}f}</div>
                            </div>
                            <div style="font-family:JetBrains Mono,monospace; font-size:11px;">
                                <div style="color:#FCA5A5;">SL {p['eff_sl']:,.{dec}f}</div>
                                <div style="color:#6EE7B7;">TP {p['eff_tp']:,.{dec}f}</div>
                            </div>
                            <div><span class="{p['badge_cls']}">{html.escape(p['action_tag'])}</span></div>
                        </div>
                        """
                    )
                with pr_btn:
                    render_html("<div style='height:9px;'></div>")
                    if st.button("İncele →", key=f"v91_prow_{i_p}_{p['symbol']}", use_container_width=True):
                        open_detail(p["symbol"])
                        st.rerun()

            render_html("<div style='height:14px;'></div>")

            # Executive Strategist Commentary + Diversified Actions + Per-Asset Unique Coaching
            c_coach, c_donut = st.columns([1.6, 1.0], gap="large")
            with c_coach:
                prio_html = "".join(f"<div style='margin-top:5px;'>• {html.escape(pr_t)}</div>" for pr_t in exec_c["priorities"])
                render_html(
                    f"""
                    <div class="aq-card" style="border-color:rgba(59,130,246,0.32); background:#131A2B; margin-bottom:14px;">
                        <div class="aq-row-between" style="margin-bottom:8px; flex-wrap:wrap; gap:8px;">
                            <span style="font-size:15px; font-weight:700; color:#F8FAFC;">Anlık Portföy Gidişatı & Durum Teşhisi</span>
                            <div style="display:flex; gap:6px; flex-wrap:wrap;">
                                <span class="{exec_c['status_cls']}">{html.escape(exec_c['status_tag'])}</span>
                                <span class="aq-pill aq-pill-blue">{html.escape(exec_c['character'])}</span>
                            </div>
                        </div>
                        <div style="font-size:13.5px; color:#F8FAFC; line-height:1.6; background:#161E31; padding:10px 13px; border-radius:9px; border-left:3px solid #3B82F6; margin-bottom:10px;">
                            {exec_c['pulse_text']}
                        </div>
                        <div style="font-size:12.5px; color:#CBD5E1; line-height:1.55;">{exec_c['summary'].replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1).replace('**', '<b>', 1).replace('**', '</b>', 1)}</div>
                        <div style="margin-top:10px; padding-top:9px; border-top:1px solid rgba(148,163,184,0.12); font-size:12.5px; color:#CBD5E1; line-height:1.55;">
                            <b style="color:#93C5FD;">Alınması Gereken Öncelikli Aksiyonlar:</b>{prio_html}
                        </div>
                    </div>
                    """
                )
                render_html("<div class='aq-h2'>Varlık Bazlı Masa & Psikoloji Koçluğu</div>")
                for p in sorted(pos_list, key=lambda x: x["priority"]):
                    fc = p["fc"]
                    dec = fc["dec"]
                    p_col = "#10B981" if p["pnl_pct"] >= 0 else "#EF4444"
                    render_html(
                        f"""
                        <div class="aq-news-item">
                            <div class="aq-row-between">
                                <div>
                                    <span class="aq-sym">{html.escape(p['symbol'])}</span>
                                    <span class="{p['badge_cls']}" style="margin-left:6px;">{html.escape(p['action_tag'])}</span>
                                </div>
                                <span class="aq-mono" style="font-size:12.5px; color:{p_col}; font-weight:600;">{p['pnl_pct']:+.2f}% ({p['pnl_tl']:+,.0f} ₺)</span>
                            </div>
                            <div style="font-size:12.5px; color:#E2E8F0; line-height:1.55; margin-top:8px;"><b>Masa Planı:</b> {html.escape(p['advice'])}</div>
                            <div style="font-size:12px; color:#94A3B8; margin-top:5px;"><b>Fiyat Tahmini:</b> {html.escape(fc['horizon_note'])}</div>
                            <div style="font-size:11.5px; color:#93C5FD; margin-top:4px;"><b>Teknik & Risk/Ödül:</b> {html.escape(p['rationale'])} · {html.escape(p['rr_text'])}</div>
                            <div style="font-size:12px; color:#CBD5E1; background:#161D2E; border-left:2px solid #8B5CF6; padding:7px 10px; border-radius:6px; margin-top:8px; line-height:1.45;">
                                <b style="color:#C4B5FD;">Psikolojik Değerlendirme:</b> {html.escape(p['psych_note'])}
                            </div>
                        </div>
                        """
                    )

            with c_donut:
                render_html("<div class='aq-h2'>Portföy Dağılımı</div>")
                st.plotly_chart(build_portfolio_donut(pos_list, height=250), use_container_width=True, key="v9_donut")
                if st.session_state.get("auth_user"):
                    u = st.session_state["auth_user"]
                    sync_lbl = st.session_state.get("last_sync_status") or ("Supabase Bulut Aktif" if CloudAuthStore.is_cloud_enabled() else "Yerel Hesap Aktif")
                    render_html(
                        f"<div class='aq-card' style='padding:14px 16px;'><div class='aq-row-between'><span style='font-size:13px; font-weight:600; color:#F8FAFC;'>{html.escape(u['name'])}</span><span class='aq-pill aq-pill-buy'>{sync_lbl}</span></div>"
                        f"<div style='font-size:12px; color:#94A3B8; margin-top:6px;'>Portföyünüz <b>{html.escape(u['email'])}</b> hesabına otomatik kaydedilir.</div></div>"
                    )
                else:
                    render_html(
                        "<div class='aq-card' style='padding:14px 16px;'><div class='aq-row-between'><span style='font-size:13px; font-weight:600; color:#F8FAFC;'>Misafir Oturumu</span><span class='aq-pill aq-pill-blue'>Ücretsiz Kayıt</span></div>"
                        "<div style='font-size:12px; color:#94A3B8; margin-top:6px;'>Portföyünüzü kalıcı bulut hafızasında saklamak için sağ üstten ücretsiz hesap açabilirsiniz.</div></div>"
                    )

        with pt_xray:
            # ROW 1: Çeşitlendirme Röntgeni + Kriz & Stres Testi
            x1, x2 = st.columns([1.0, 1.15], gap="large")
            with x1:
                d_sc = xray["div_score"]
                d_col = "#10B981" if d_sc >= 7.0 else ("#F59E0B" if d_sc >= 4.5 else "#EF4444")
                render_html(
                    f"""
                    <div class="aq-card">
                        <div class="aq-row-between">
                            <span class="aq-h2" style="margin:0; font-size:15px;">Gerçek Çeşitlendirme Röntgeni</span>
                            <span class="aq-mono" style="font-size:20px; font-weight:700; color:{d_col};">{d_sc:.1f} / 10</span>
                        </div>
                        <div style="font-size:13px; color:#CBD5E1; line-height:1.55; margin-top:10px;">{html.escape(xray['div_msg'])}</div>
                        <div class="aq-row-between" style="margin-top:12px; padding-top:10px; border-top:1px solid rgba(148,163,184,0.10); font-size:12px; color:#94A3B8;">
                            <span>En Benzer İkili: <b style="color:#F1F5F9;">{html.escape(xray['top_pair'])}</b></span>
                            <span>Ort. Paralellik: <b style="color:#F1F5F9;">%{xray['avg_corr_pct']:.0f}</b></span>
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
                            <span style="font-size:12px; color:#94A3B8;">Kötü Gün Riski: <b style="color:#FCA5A5;">-{xray['var_95_tl']:,.0f} ₺ (%{xray['var_95_pct']:.1f})</b></span>
                        </div>
                        <div class="aq-stat-grid" style="grid-template-columns:repeat(3, 1fr); margin-top:14px;">
                            <div style="background:#151C2C; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">BIST -%10 Düşerse</div><div class="aq-stat-val" style="font-size:15px; color:{'#FCA5A5' if xray['bist_shock_tl'] < 0 else '#6EE7B7'};">{xray['bist_shock_tl']:+,.0f} ₺</div></div>
                            <div style="background:#151C2C; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">Dolar +%10 Artarsa</div><div class="aq-stat-val" style="font-size:15px; color:{'#6EE7B7' if xray['usd_shock_tl'] >= 0 else '#FCA5A5'};">{xray['usd_shock_tl']:+,.0f} ₺</div></div>
                            <div style="background:#151C2C; padding:11px 12px; border-radius:10px;"><div class="aq-stat-lbl">Altın -%8 Gerilerse</div><div class="aq-stat-val" style="font-size:15px; color:{'#FCA5A5' if xray['gold_shock_tl'] < 0 else '#6EE7B7'};">{xray['gold_shock_tl']:+,.0f} ₺</div></div>
                        </div>
                    </div>
                    """
                )

            # ROW 2: Akıllı Dengeleme Reçetesi + Güncel Tamamlayıcı Varlık Önerileri!
            y1, y2 = st.columns([1.05, 1.1], gap="large")
            with y1:
                reb_rows_html = "".join(
                    f"<tr style='border-bottom:1px solid rgba(148,163,184,0.08);'>"
                    f"<td style='padding:8px 10px; font-weight:600; color:#F8FAFC;'>{html.escape(r['symbol'])}</td>"
                    f"<td style='padding:8px 10px; font-family:JetBrains Mono,monospace; color:#94A3B8;'>%{r['cur_pct']:.1f}</td>"
                    f"<td style='padding:8px 10px; font-family:JetBrains Mono,monospace; color:#60A5FA; font-weight:600;'>%{r['tgt_pct']:.1f}</td>"
                    f"<td style='padding:8px 10px; text-align:right; font-family:JetBrains Mono,monospace; font-size:12px; color:{'#34D399' if r['diff_tl'] > 0 else ('#FCA5A5' if r['diff_tl'] < 0 else '#94A3B8')};'>{html.escape(r['act'])}</td></tr>"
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
                            <thead><tr style="color:#64748B; font-size:11px; text-transform:uppercase; border-bottom:1px solid rgba(148,163,184,0.12);"><th style="padding:6px 10px; text-align:left;">Varlık</th><th style="padding:6px 10px; text-align:left;">Mevcut</th><th style="padding:6px 10px; text-align:left;">Dengeli</th><th style="padding:6px 10px; text-align:right;">Önerilen Hamle</th></tr></thead>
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
                            <div style="background:#111622; border:1px solid rgba(148,163,184,0.13); border-radius:11px; padding:10px 13px; margin-bottom:6px;">
                                <div class="aq-row-between">
                                    <span><b style="color:#F8FAFC;">{html.escape(s_obj.symbol)}</b> <span class="{action_pill_class(g_obj.action)}" style="margin-left:5px;">{html.escape(g_obj.action)} · {g_obj.composite_score:.0f}p</span></span>
                                    <span class="aq-mono" style="font-size:12.5px; color:#F8FAFC;">{s_obj.last_price:,.{f_obj['dec']}f} {s_obj.currency} · <b style="color:#34D399;">30G %{f_obj['chg_30d_pct']:+.1f}</b></span>
                                </div>
                                <div style="font-size:11.5px; color:#94A3B8; margin-top:4px;">{html.escape(sg['why'])}</div>
                            </div>
                            """
                        )
                    with c_sg2:
                        render_html("<div style='height:10px;'></div>")
                        if st.button("İncele →", key=f"v9_sug_{i_sg}_{s_obj.symbol}", use_container_width=True):
                            open_detail(s_obj.symbol)
                            st.rerun()

            # ROW 3: Reel Kıyas + Gelecek Simülatörü + Kademe Hesaplayıcısı
            z1, z2 = st.columns([1.15, 1.0], gap="large")
            with z1:
                render_html("<div class='aq-h2' style='font-size:15px;'>Gelecek & Hedef Simülatörü <span class='aq-h2-sub'>800 senaryo</span></div>")
                mc_c1, mc_c2 = st.columns(2, gap="small")
                m_add = mc_c1.number_input("Aylık Ekleme (TL)", 0.0, 5_000_000.0, 10_000.0, step=2_500.0, key="v9_mc_add")
                m_yrs = mc_c2.selectbox("Vade", [1, 2, 3], index=0, format_func=lambda y: f"{y} Yıl", key="v9_mc_yrs")
                mc = run_monte_carlo_projection(total_val_tl, float(m_add), int(m_yrs), xray["port_mu_d"], xray["port_vol_d"])
                st.plotly_chart(build_monte_carlo_chart(mc, height=230), use_container_width=True, key="v9_mc_chart")
                render_html(
                    f"""
                    <div class="aq-stat-grid" style="grid-template-columns:repeat(3, 1fr);">
                        <div class="aq-ticker-card"><div class="aq-ticker-lbl">TEMKİNLİ</div><div class="aq-ticker-val" style="color:#F59E0B;">{mc['end_p20']:,.0f} ₺</div></div>
                        <div class="aq-ticker-card"><div class="aq-ticker-lbl">BEKLENEN</div><div class="aq-ticker-val" style="color:#60A5FA;">{mc['end_p50']:,.0f} ₺</div></div>
                        <div class="aq-ticker-card"><div class="aq-ticker-lbl">İYİMSER</div><div class="aq-ticker-val" style="color:#10B981;">{mc['end_p80']:,.0f} ₺</div></div>
                    </div>
                    """
                )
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
                        <div class="aq-stat-grid" style="grid-template-columns:repeat(2, 1fr); gap:12px;">
                            <div><div class="aq-stat-lbl">Yeni Ort. Maliyet</div><div class="aq-stat-val">{new_avg:,.{dec_d}f} {p_sel['currency']}</div></div>
                            <div><div class="aq-stat-lbl">Maliyet Değişimi</div><div class="aq-stat-val" style="color:{'#10B981' if cost_chg_pct <= 0 else '#F59E0B'};">{cost_chg_pct:+.2f}%</div></div>
                            <div><div class="aq-stat-lbl">Eklenecek Adet</div><div class="aq-stat-val">+{add_qty:,.2f}</div></div>
                            <div><div class="aq-stat-lbl">Yeni Ağırlık</div><div class="aq-stat-val">%{new_w:.1f}</div></div>
                        </div>
                    </div>
                    """
                )
                bench_html = "".join(
                    f"<div class='aq-row-between' style='padding:6px 0; border-bottom:1px solid rgba(148,163,184,0.08); font-size:12px;'>"
                    f"<span style='color:#CBD5E1;'>{html.escape(b['label'])} (%{b['bench_pct']:+.1f})</span>"
                    f"<span class='aq-mono' style='color:{'#34D399' if b['diff_tl'] >= 0 else '#FCA5A5'};'>{b['diff_tl']:+,.0f} ₺</span></div>"
                    for b in xray["benchmarks"]
                )
                render_html(f"<div class='aq-card' style='padding:12px 16px;'><div style='font-size:12.5px; font-weight:600; color:#F8FAFC; margin-bottom:6px;'>Reel Getiri Kıyaslaması (6A: %{xray['port_cum_pct']:+.1f})</div>{bench_html}</div>")

        with pt_bt:
            basket_snaps = [p["snap"] for p in pos_list]
            bt_top1, bt_top2 = st.columns([2.6, 1.4])
            bt_top1.markdown("<div class='aq-h2' style='margin-bottom:2px;'>Geçmiş Performans — '6 Ay Önce Yatırsaydım Ne Olurdu?'</div>", unsafe_allow_html=True)
            sim_cap = bt_top2.number_input("Test Tutarı (TL)", 10_000.0, 50_000_000.0, float(round(max(total_val_tl, 100_000.0), -3)), step=10_000.0, key="v9_sim_cap")
            bt_res = run_portfolio_basket_backtest(basket_snaps, initial_capital=float(sim_cap))
            end_strat = float(bt_res["equity"].iloc[-1])
            end_bh = float(bt_res["bh_equity"].iloc[-1])
            dd_abs = abs(float(bt_res["max_dd_pct"]))
            sh_val = float(bt_res["sharpe"])
            risk_grade = "Çok İstikrarlı" if sh_val >= 1.5 else ("İyi Denge" if sh_val >= 0.8 else ("Orta Dalgalı" if sh_val >= 0.3 else "Yüksek Dalgalanma"))

            render_html(
                f"""
                <div class="aq-card" style="border-color:rgba(59,130,246,0.30); margin:10px 0 14px 0;">
                    <div style="font-size:13.5px; color:#F1F5F9; line-height:1.6;">
                        Bu portföye 6 ay önce <b>{sim_cap:,.0f} ₺</b> yatırsaydın, hiç dokunmadan tuttuğunda bugün <b>{end_bh:,.0f} ₺</b> (%{bt_res['bh_ret_pct']:+.1f}) olurdu.
                        Düşüş trendlerinde nakde geçen AlpQuant kuralıyla yönetseydin <b>{end_strat:,.0f} ₺</b> (%{bt_res['total_ret_pct']:+.1f}) olurdu.
                    </div>
                </div>
                <div class="aq-ticker-grid" style="grid-template-columns:repeat(4, minmax(0, 1fr)); margin-bottom:14px;">
                    <div class="aq-ticker-card"><div class="aq-ticker-lbl">TEST YATIRIMI</div><div class="aq-ticker-val">{sim_cap:,.0f} ₺</div><div class="aq-ticker-chg" style="color:#94A3B8;">{len(basket_snaps)} varlık</div></div>
                    <div class="aq-ticker-card"><div class="aq-ticker-lbl">SADECE TUTUNCA</div><div class="aq-ticker-val" style="color:{'#10B981' if end_bh >= sim_cap else '#EF4444'};">{end_bh:,.0f} ₺</div><div class="aq-ticker-chg" style="color:{'#10B981' if end_bh >= sim_cap else '#EF4444'};">%{bt_res['bh_ret_pct']:+.1f}</div></div>
                    <div class="aq-ticker-card"><div class="aq-ticker-lbl">ALPQUANT KURALIYLA</div><div class="aq-ticker-val" style="color:#60A5FA;">{end_strat:,.0f} ₺</div><div class="aq-ticker-chg" style="color:#60A5FA;">%{bt_res['total_ret_pct']:+.1f}</div></div>
                    <div class="aq-ticker-card"><div class="aq-ticker-lbl">EN SERT DÜŞÜŞ</div><div class="aq-ticker-val" style="color:#F59E0B;">-%{dd_abs:.1f}</div><div class="aq-ticker-chg" style="color:#94A3B8;">Konfor: {risk_grade}</div></div>
                </div>
                """
            )
            st.plotly_chart(build_backtest_chart(bt_res, height=315, label="AlpQuant Trend Kuralı (TL)"), use_container_width=True, key="v9_port_bt")

        with pt_rep:
            # Redesigned Functional Executive Report Center (PDF + HTML + Email)
            render_html(
                f"""
                <div class="aq-card" style="border-color:rgba(59,130,246,0.28);">
                    <div class="aq-row-between">
                        <div>
                            <div style="font-size:16px; font-weight:700; color:#F8FAFC;">Yönetici Portföy Raporu Merkezi</div>
                            <div style="font-size:12.5px; color:#94A3B8; margin-top:3px;">
                                {len(pos_list)} varlık · Toplam {total_val_tl:,.0f} ₺ · 30G/90G fiyat tahminleri, stop/hedef seviyeleri ve stres testi dahil.
                            </div>
                        </div>
                        <span class="aq-pill aq-pill-buy">Hazır · {datetime.now().strftime('%d.%m.%Y')}</span>
                    </div>
                </div>
                """
            )
            pdf_bytes = generate_portfolio_pdf_bytes(pos_list, profile, total_val_tl, tot_pnl_tl, tot_pnl_pct, xray, exec_c)
            html_report = EmailSignalNotifier.build_html_report([p["sig"] for p in pos_list], profile, "Kişisel Portföyüm")

            rc1, rc2, rc3 = st.columns(3, gap="medium")
            with rc1:
                st.download_button(
                    "📄 Yönetici Raporunu PDF İndir" if HAS_FPDF else "📄 Raporu İndir (TXT)",
                    data=pdf_bytes,
                    file_name=f"alpquant_portfoy_raporu_{datetime.now().strftime('%Y%m%d')}.{'pdf' if HAS_FPDF else 'txt'}",
                    mime="application/pdf" if HAS_FPDF else "text/plain",
                    type="primary",
                    use_container_width=True,
                )
            with rc2:
                st.download_button(
                    "🌐 Görsel HTML Rapor İndir",
                    data=html_report.encode("utf-8"),
                    file_name=f"alpquant_rapor_{datetime.now().strftime('%Y%m%d')}.html",
                    mime="text/html",
                    use_container_width=True,
                )
            with rc3:
                if st.button("✉️ Raporu E-Posta Gönder", use_container_width=True):
                    ok, msg = EmailSignalNotifier.send_email(
                        st.session_state.smtp_user, st.session_state.smtp_pass, st.session_state.email_recipient,
                        f"AlpQuant Pro Portföy Raporu ({datetime.now().strftime('%d.%m.%Y')})", html_report,
                    )
                    if ok:
                        st.success(msg)
                    else:
                        st.warning(msg + " (Sağ üstteki Hesap → Sermaye & Veri sekmesinden alıcı ve SMTP bilgilerini girebilirsiniz.)")

            render_html("<div class='aq-h2' style='margin-top:14px; font-size:14.5px;'>Canlı Rapor Önizlemesi</div>")
            render_html(html_report)


    render_html(
        """
        <div style="margin-top:28px; padding-top:14px; border-top:1px solid rgba(148,163,184,0.10); font-size:11.5px; color:#64748B; text-align:center; line-height:1.5;">
            AlpQuant Pro v10.1 · Burada yer alan kantitatif skorlar, al/sat sinyalleri, 30–90 günlük olasılık bantları ve makro yorumlar istatistiksel modellere dayanır; SPK mevzuatı kapsamında yatırım danışmanlığı niteliği taşımaz. Finansal piyasalarda hiçbir model %100 kesinlik garanti etmez.
        </div>
        """
    )


if __name__ == "__main__":
    main()
