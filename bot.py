#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAU/USD SIGNAL BOT
==================
Envoie une alerte Telegram UNIQUEMENT si :
  - au moins MIN_CONFLUENCES (8) des 13 confluences sont alignées dans le même sens, ET
  - les garde-fous sont OK : structure, multi-UT, pas d'annonce, R/R, bougie de déclenchement.
Sinon : silence total.

Chaque alerte = 3 positions (TP1, TP2, TP3), même SL. Dès TP1 : "SL des positions 2 et 3 -> entrée",
puis suivi de TP2, TP3 ou du retour à l'entrée.

Commandes :
  python bot.py                    # un cycle live (ce que fait GitHub Actions)
  python bot.py --dry-run          # idem mais n'envoie rien et n'écrit pas l'état
  python bot.py --test-telegram    # message de test
  python bot.py --backtest --days 40

Sections : 1 Config · 2 Utilitaires · 3 Données · 4 Indicateurs · 5 Confluences
           6 Construction du trade · 7 Moteur · 8 Suivi · 9 Telegram · 10 État
           11 Cycle live · 12 Backtest · 13 CLI
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import time as dtime
from pathlib import Path
from typing import NamedTuple, Optional

import numpy as np
import pandas as pd
import requests

# ======================================================================
# 1. CONFIG  (tout ce qu'on peut régler est ici)
# ======================================================================
SYMBOL = "XAU/USD"
PIP = 0.10                         # 1 pip = 0,10 $ sur l'or  (50 pips = 5 $)
MIN_CONFLUENCES = int(os.environ.get("MIN_CONFLUENCES", "8"))   # 13 = tout doit être aligné
LANG = os.environ.get("BOT_LANG", "fr")                          # "fr" ou "en"
STATE_PATH = Path(os.environ.get("STATE_PATH", "state.json"))    # signaux suivis (commité par le workflow)
CACHE_PATH = Path(os.environ.get("CACHE_PATH", "cache.json"))    # calendrier + dernière bougie vue (actions/cache)

# --- Gestion du trade
MIN_TP1_PIPS = 50                  # jamais de TP1 sous 50 pips
TP1_R, TP2_R, TP3_R = 1.0, 2.0, 3.0   # TP1 >= 1R, TP2 >= 2R, TP3 >= 3R
N_POS = 3                          # 1 alerte = 3 positions de même taille (une par TP)
SL_BUFFER_ATR = 0.25               # marge sous l'invalidation
SL_MIN_ATR, SL_MAX_ATR = 0.6, 3.0  # SL jamais trop serré / trop large
SIGNAL_MAX_AGE_H = 36              # un signal non résolu est clos après 36 h
COOLDOWN_BARS = 8                  # pas de nouveau signal même sens/UT avant 8 bougies
MAX_DRIFT_R = 0.5                  # si le prix a déjà fui de > 0,5R de l'entrée : on ne l'envoie pas

# --- Annonces (calendrier gratuit Forex Factory)
NEWS_CURRENCIES = {"USD"}
NEWS_IMPACTS = {"High"}
NEWS_BEFORE_MIN, NEWS_AFTER_MIN = 60, 30
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# --- Détection
PIVOT_N = 3                        # bougies de chaque côté pour valider un pivot
ZZ_ATR = 1.0                       # taille mini d'une vague (en ATR) pour le zigzag
RETEST_LB = 8                      # fenêtre "le prix vient de toucher la zone"
SWEEP_LB = 8
OB_LB, FVG_LB, BREAK_LB = 60, 50, 30
STRONG_LEVEL = 3                   # poids mini d'un niveau S/R "fort"


class Setup(NamedTuple):
    name: str
    ltf: str     # unité de temps d'entrée
    mtf: str
    htf: str


# UT la plus haute d'abord : si plusieurs déclenchent, la plus haute gagne.
SETUPS = [Setup("H1", "1h", "4h", "1day"), Setup("M15", "15min", "1h", "4h")]
H4_SETUP = Setup("H4", "4h", "1day", "1week")
M30_SETUP = Setup("M30", "30min", "2h", "1day")  # candidat, en test (--backtest-m30)   # retiré du live (backtest décevant), gardé pour --backtest-h4
TF_MIN = {"15min": 15, "30min": 30, "1h": 60, "2h": 120, "4h": 240, "1day": 1440, "1week": 10080}
OUTPUTSIZE = {"15min": 500, "30min": 500, "1h": 400, "2h": 300, "4h": 300, "1day": 260, "1week": 200}
EVAL_EVERY_MAX = 60                # une UT > 1h est réévaluée chaque heure (bougie close la plus récente)


def eval_step(setup: "Setup") -> int:
    return min(TF_MIN[setup.ltf], EVAL_EVERY_MAX)


def max_age_h(setup_name: str) -> float:
    """Durée de vie max d'un signal : 36 h, ou 30 bougies de son UT si c'est plus long (H4 : 120 h)."""
    s = next(x for x in SETUPS + [H4_SETUP, M30_SETUP] if x.name == setup_name)
    return max(SIGNAL_MAX_AGE_H, 30 * TF_MIN[s.ltf] / 60)
MIN_BARS = {"ltf": 150, "mtf": 90, "htf": 60}

CONFLUENCE_KEYS = ["structure", "liquidity", "order_block", "fibonacci", "session", "news", "fvg",
                   "elliott", "rsi_div", "multi_tf", "break_retest", "support_resistance", "risk_reward"]
GATES = ["structure", "multi_tf", "news", "risk_reward"]   # obligatoires, en plus de la bougie de déclenchement

LABELS = {
    "structure": ("Structure de marché", "Market structure"),
    "liquidity": ("Liquidité (sweep)", "Liquidity sweep"),
    "order_block": ("Order block", "Order block"),
    "fibonacci": ("Fibonacci 0,5-0,786", "Fibonacci 0.5-0.786"),
    "session": ("Session Londres/NY", "London/NY session"),
    "news": ("Pas d'annonce", "No news"),
    "fvg": ("FVG", "FVG"),
    "elliott": ("Vagues d'Elliott", "Elliott waves"),
    "rsi_div": ("Divergence RSI", "RSI divergence"),
    "multi_tf": ("Multi-UT", "Multi-timeframe"),
    "break_retest": ("Cassure + retest", "Break + retest"),
    "support_resistance": ("Support/Résistance", "Support/Resistance"),
    "risk_reward": ("Risque/Rendement", "Risk/Reward"),
}

TEXT = {
    "fr": {
        "buy": "ACHAT", "sell": "VENTE", "entry": "Entrée", "conf": "Confluences",
        "missing": "Manquantes",
        "split": "📦 Ouvre <b>3 positions</b> de même taille (lot total ÷ 3), même SL :\n  • Pos. 1 → TP1 · Pos. 2 → TP2 · Pos. 3 → TP3\n  Dès TP1 : SL des pos. 2 et 3 au point d'entrée.",
        "TP1": "✅ <b>TP1 atteint</b> ({side} {tf}) — position 1 clôturée\n➡️ <b>Déplace le SL des positions 2 et 3 au point d'entrée : {entry}</b>\nTP2 : {tp2} · TP3 : {tp3}",
        "TP2": "✅ <b>TP2 atteint</b> ({side} {tf}) — position 2 clôturée\nPosition 3 toujours ouverte, SL à l'entrée ({entry}), TP3 : {tp3}",
        "TP3": "🎯 <b>TP3 atteint</b> ({side} {tf}) — position 3 clôturée, trade terminé (+{r}R au total)",
        "SL": "❌ <b>SL touché</b> ({side} {tf}) — les 3 positions sont clôturées (−1R)",
        "BE1": "⚪ <b>Retour à l'entrée</b> ({side} {tf}) — positions 2 et 3 sorties à 0 · total +{r}R (TP1)",
        "BE2": "⚪ <b>Retour à l'entrée</b> ({side} {tf}) — position 3 sortie à 0 · total +{r}R (TP1+TP2)",
        "EXP": "⌛ <b>Signal expiré</b> ({side} {tf}) — non résolu après {h} h : clôture ce qui reste ouvert.",
        "test": "✅ Bot XAU/USD connecté. Silence = pas de setup valide.",
        "warn": "⚠️ Bot XAU/USD : {msg}",
    },
    "en": {
        "buy": "BUY", "sell": "SELL", "entry": "Entry", "conf": "Confluences",
        "missing": "Missing",
        "split": "📦 Open <b>3 positions</b> of equal size (total lot ÷ 3), same SL:\n  • Pos. 1 → TP1 · Pos. 2 → TP2 · Pos. 3 → TP3\n  Once TP1 hits: move SL of pos. 2 and 3 to entry.",
        "TP1": "✅ <b>TP1 hit</b> ({side} {tf}) — position 1 closed\n➡️ <b>Move SL of positions 2 and 3 to entry: {entry}</b>\nTP2: {tp2} · TP3: {tp3}",
        "TP2": "✅ <b>TP2 hit</b> ({side} {tf}) — position 2 closed\nPosition 3 still open, SL at entry ({entry}), TP3: {tp3}",
        "TP3": "🎯 <b>TP3 hit</b> ({side} {tf}) — position 3 closed, trade done (+{r}R total)",
        "SL": "❌ <b>SL hit</b> ({side} {tf}) — all 3 positions closed (−1R)",
        "BE1": "⚪ <b>Back to entry</b> ({side} {tf}) — positions 2 and 3 out at 0 · total +{r}R (TP1)",
        "BE2": "⚪ <b>Back to entry</b> ({side} {tf}) — position 3 out at 0 · total +{r}R (TP1+TP2)",
        "EXP": "⌛ <b>Signal expired</b> ({side} {tf}) — unresolved after {h} h: close what is still open.",
        "test": "✅ XAU/USD bot connected. Silence = no valid setup.",
        "warn": "⚠️ XAU/USD bot: {msg}",
    },
}

DRY = False
LAST_REPORT: list[str] = []


# ======================================================================
# 2. UTILITAIRES
# ======================================================================
def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def tt(key: str) -> str:
    return TEXT.get(LANG, TEXT["fr"])[key]


def label(key: str) -> str:
    return LABELS[key][0 if LANG == "fr" else 1]


def in_session(ts: pd.Timestamp) -> tuple[bool, str]:
    """Londres 08:00-16:30 (heure de Londres) ou New York 08:00-17:00 (heure de NY), jours ouvrés."""
    if ts.weekday() >= 5:
        return False, "week-end"
    lon, ny = ts.tz_convert("Europe/London"), ts.tz_convert("America/New_York")
    if dtime(8, 0) <= lon.time() < dtime(16, 30):
        return True, "Londres"
    if dtime(8, 0) <= ny.time() < dtime(17, 0):
        return True, "New York"
    return False, "hors session"


def market_closed(now: pd.Timestamp) -> bool:
    wd, h = now.weekday(), now.hour
    return wd == 5 or (wd == 6 and h < 22) or (wd == 4 and h >= 22)


# ======================================================================
# 3. DONNÉES  (Twelve Data, offre gratuite)
# ======================================================================
def fetch_series(interval: str, api_key: str, outputsize: int) -> pd.DataFrame:
    params = dict(symbol=SYMBOL, interval=interval, outputsize=outputsize,
                  timezone="UTC", order="asc", apikey=api_key)
    err: Optional[Exception] = None
    for attempt in range(3):
        try:
            j = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=30).json()
            if j.get("status") == "error" or "values" not in j:
                raise RuntimeError(f"Twelve Data ({interval}) : {j.get('message', j)}")
            df = pd.DataFrame(j["values"])
            df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
            df = df.set_index("datetime").sort_index()[["open", "high", "low", "close"]].astype(float)
            return df[~df.index.duplicated(keep="last")].dropna()
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(6 * (attempt + 1))
    raise RuntimeError(f"Données indisponibles ({interval}) : {err}")


def fetch_all(api_key: str, sizes: Optional[dict] = None) -> dict[str, pd.DataFrame]:
    need = sorted({tf for s in SETUPS for tf in (s.ltf, s.mtf, s.htf)} | {"15min"}, key=TF_MIN.get)
    sizes = sizes or OUTPUTSIZE
    out = {}
    for i, tf in enumerate(need):
        out[tf] = fetch_series(tf, api_key, sizes[tf])
        if i < len(need) - 1:
            time.sleep(1.5)
    return out


def asof(df: pd.DataFrame, interval: str, T: pd.Timestamp) -> pd.DataFrame:
    """Bougies entièrement closes à l'instant T."""
    return df[df.index + pd.Timedelta(minutes=TF_MIN[interval]) <= T]


# ======================================================================
# 4. INDICATEURS, PIVOTS, ZIGZAG
# ======================================================================
class Pv(NamedTuple):
    pos: int
    price: float
    kind: str   # "H" ou "L"


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    out = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    return out.where(dn != 0, 100.0).fillna(50.0)


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def mirror(df: pd.DataFrame) -> pd.DataFrame:
    """Marché inversé : toute détection 'achat' devient une détection 'vente'."""
    return pd.DataFrame({"open": -df["open"], "high": -df["low"], "low": -df["high"], "close": -df["close"]},
                        index=df.index)


def find_pivots(df: pd.DataFrame, n: int) -> list[Pv]:
    """Pivots confirmés uniquement (n bougies de chaque côté) -> aucun regard dans le futur."""
    w = 2 * n + 1
    h, l = df["high"], df["low"]
    ph = (h == h.rolling(w, center=True).max()).to_numpy()
    pl = (l == l.rolling(w, center=True).min()).to_numpy()
    hv, lv = h.to_numpy(), l.to_numpy()
    out = [Pv(int(i), float(hv[i]), "H") for i in np.flatnonzero(ph)]
    out += [Pv(int(i), float(lv[i]), "L") for i in np.flatnonzero(pl)]
    out.sort(key=lambda p: (p.pos, p.kind))
    return out


def zigzag(df: pd.DataFrame, n: int, min_swing: float) -> list[Pv]:
    """Pivots alternés H/L/H/L, en ignorant les vagues plus petites que min_swing."""
    out: list[Pv] = []
    for p in find_pivots(df, n):
        if not out:
            out.append(p)
            continue
        last = out[-1]
        if p.kind == last.kind:
            if (p.kind == "H" and p.price > last.price) or (p.kind == "L" and p.price < last.price):
                out[-1] = p
            continue
        if abs(p.price - last.price) >= min_swing:
            out.append(p)
    return out


def structure_bias(zz: list[Pv]) -> int:
    highs = [p.price for p in zz if p.kind == "H"][-2:]
    lows = [p.price for p in zz if p.kind == "L"][-2:]
    if len(highs) < 2 or len(lows) < 2:
        return 0
    if highs[1] > highs[0] and lows[1] > lows[0]:
        return 1
    if highs[1] < highs[0] and lows[1] < lows[0]:
        return -1
    return 0


def tf_bias(df: pd.DataFrame) -> int:
    a = float(atr(df).iloc[-1])
    sb = structure_bias(zigzag(df, PIVOT_N, ZZ_ATR * a))
    c, e = float(df["close"].iloc[-1]), float(ema(df["close"], 50).iloc[-1])
    if c > e and sb != -1:
        return 1
    if c < e and sb != 1:
        return -1
    return 0


def session_levels(df: pd.DataFrame) -> dict[str, float]:
    """Plus bas / haut de la veille et de la session asiatique du jour (00-07h UTC)."""
    days = df.index.normalize()
    uniq = days.unique()
    out: dict[str, float] = {}
    if len(uniq) >= 2:
        prev = df[days == uniq[-2]]
        out["PDL"], out["PDH"] = float(prev["low"].min()), float(prev["high"].max())
    today = df[days == uniq[-1]]
    asia = today[today.index.hour < 7]
    if len(asia) >= 3:
        out["ASIA_L"], out["ASIA_H"] = float(asia["low"].min()), float(asia["high"].max())
    return out


def sr_levels(ltf: pd.DataFrame, mtf: pd.DataFrame, htf: pd.DataFrame, a: float) -> list[tuple[float, int]]:
    """Niveaux S/R = pivots regroupés. Poids : UT d'entrée 1, UT moyenne 2, UT haute 3 (fort si poids >= 3)."""
    pts = [p.price for p in find_pivots(ltf.iloc[-300:], 5)]
    pts += [p.price for p in find_pivots(mtf.iloc[-200:], 3)] * 2
    pts += [p.price for p in find_pivots(htf.iloc[-150:], 3)] * 3
    pts.sort()
    levels, grp = [], []
    for p in pts:
        if grp and p - grp[0] > 0.8 * a:
            levels.append((float(np.mean(grp)), len(grp)))
            grp = []
        grp.append(p)
    if grp:
        levels.append((float(np.mean(grp)), len(grp)))
    return levels


# ======================================================================
# 5. CONFLUENCES  (toutes écrites pour un ACHAT ; la vente = marché miroir)
# ======================================================================
class Feat:
    """Calculs communs, faits une seule fois par (setup, sens)."""

    def __init__(self, ltf, mtf, htf, sgn: int, now: pd.Timestamp, events):
        self.ltf, self.mtf, self.htf, self.sgn, self.now, self.events = ltf, mtf, htf, sgn, now, events
        self.atr_s = atr(ltf)
        self.a = float(self.atr_s.iloc[-1])
        self.rsi_s = rsi(ltf["close"])
        self.o, self.h, self.l, self.c = (ltf[k].to_numpy() for k in ("open", "high", "low", "close"))
        self.n = len(ltf)
        self.piv = find_pivots(ltf, PIVOT_N)
        self.piv5 = find_pivots(ltf, 5)
        self.zz = zigzag(ltf, PIVOT_N, ZZ_ATR * self.a)
        self.levels = sr_levels(ltf, mtf, htf, self.a)
        self.sess = session_levels(ltf)
        self.info: dict = {}
        self.trade: Optional[dict] = None

    def px(self, v: float) -> str:
        return f"{self.sgn * v:.2f}"


def c_structure(F: Feat):
    ok = structure_bias(F.zz) == 1
    lows = [p.price for p in F.zz if p.kind == "L"]
    ok = ok and bool(lows) and F.c[-1] > lows[-1]
    return ok, "HH/HL intacts" if ok else "structure non alignée"


def c_multi_tf(F: Feat):
    bm, bh = tf_bias(F.mtf), tf_bias(F.htf)
    ok = bm == 1 and bh == 1
    return ok, "UT sup. alignées" if ok else f"UT sup. non alignées (mtf={bm}, htf={bh})"


def c_session(F: Feat):
    ok, name = in_session(F.now)
    return ok, name


def c_news(F: Feat):
    if F.events is None:
        return False, "calendrier indisponible (par prudence : pas de signal)"
    lo = F.now - pd.Timedelta(minutes=NEWS_AFTER_MIN)
    hi = F.now + pd.Timedelta(minutes=NEWS_BEFORE_MIN)
    near = [e for e in F.events if lo <= e <= hi]
    return (not near), ("aucune annonce majeure proche" if not near else f"annonce à {near[0].strftime('%H:%M')} UTC")


def c_liquidity(F: Feat):
    """Balayage de liquidité : mèche sous un creux majeur / le bas de la veille / le bas asiatique,
    puis clôture au-dessus du niveau, dans la moitié haute de la bougie."""
    n, a = F.n, F.a
    levels = [(p.price, p.pos) for p in F.piv5 if p.kind == "L" and n - 80 <= p.pos <= n - 1 - 5]
    levels += [(F.sess[k], -1) for k in ("PDL", "ASIA_L") if k in F.sess]
    for s in range(n - 1, n - 1 - SWEEP_LB, -1):
        rng = F.h[s] - F.l[s]
        if rng <= 0 or (F.c[s] - F.l[s]) / rng < 0.5:
            continue
        for lv, pos in levels:
            if pos != -1 and pos > s - 2:
                continue
            if lv - 1.5 * a <= F.l[s] < lv - 0.1 * a and F.c[s] > lv:
                F.info["sweep"] = float(F.l[s:].min())
                return True, f"sweep sous {F.px(lv)}"
    return False, "pas de sweep récent"


def c_order_block(F: Feat):
    n, a = F.n, F.a
    atr_a = F.atr_s.to_numpy()
    for i in range(n - 3, max(8, n - OB_LB), -1):
        body = F.c[i] - F.o[i]
        if body <= 0 or body < 1.0 * atr_a[i]:
            continue
        if F.c[i] <= F.h[max(0, i - 6):i].max():          # le déplacement doit casser la structure
            continue
        j = next((k for k in range(i - 1, max(0, i - 6) - 1, -1) if F.c[k] < F.o[k]), None)
        if j is None:
            continue
        zl, zh = float(F.l[j]), float(F.h[j])
        if F.c[i + 1:].min() < zl:                          # OB invalidé
            continue
        if F.l[-RETEST_LB:].min() <= zh + 0.1 * a and F.c[-1] >= zl:
            F.info["ob"] = (zl, zh)
            return True, f"OB {F.px(zl)}-{F.px(zh)}"
    return False, "pas d'OB retesté"


def c_fvg(F: Feat):
    n, a = F.n, F.a
    for i in range(n - 2, max(2, n - FVG_LB), -1):
        gl, gh = float(F.h[i - 2]), float(F.l[i])
        if gh - gl < 0.15 * a:
            continue
        if F.l[i + 1:].min() < gl:                          # comblé
            continue
        if F.l[max(i + 1, n - RETEST_LB):].min() <= gh + 0.05 * a and F.c[-1] >= gl:
            F.info["fvg"] = (gl, gh)
            return True, f"FVG {F.px(gl)}-{F.px(gh)}"
    return False, "pas de FVG retesté"


def c_fibonacci(F: Feat):
    hi = [k for k, p in enumerate(F.zz) if p.kind == "H"]
    if not hi or hi[-1] == 0:
        return False, "pas de jambe"
    B, A = F.zz[hi[-1]], F.zz[hi[-1] - 1]
    leg = B.price - A.price
    if leg < 2 * F.a or B.pos < F.n - 80:
        return False, "jambe trop petite/ancienne"
    if F.h[B.pos + 1:].max() > B.price:
        return False, "jambe en extension"
    low_since = float(F.l[B.pos + 1:].min())
    r_low, r_close = (B.price - low_since) / leg, (B.price - F.c[-1]) / leg
    ok = 0.45 <= r_low <= 0.85 and r_close <= 0.80 and F.c[-1] > low_since
    if ok:
        F.info["fib"] = (A.price, B.price)
    return ok, f"repli {r_low:.0%} de la jambe" if ok else f"repli {r_low:.0%} hors zone"


def c_elliott(F: Feat):
    zz, a = F.zz, F.a
    if len(zz) < 3 or zz[-1].kind != "L" or zz[-1].pos < F.n - 20 or F.c[-1] < zz[-1].price + 0.3 * a:
        return False, "pas de fin de correction"
    L2, H1, L0 = zz[-1], zz[-2], zz[-3]
    w1 = H1.price - L0.price
    if w1 >= 1.5 * a and L2.price > L0.price:
        r2 = (H1.price - L2.price) / w1
        if 0.382 <= r2 <= 0.886:
            return True, f"début vague 3 (vague 2 = {r2:.0%})"
    if len(zz) >= 5:
        L0, H1, L2, H3, L4 = (p.price for p in zz[-5:])
        w1, w3 = H1 - L0, H3 - L2
        if L2 > L0 and H3 > H1 and w3 >= w1 and L4 > H1:
            r4 = (H3 - L4) / w3
            if 0.236 <= r4 <= 0.5:
                return True, f"début vague 5 (vague 4 = {r4:.0%})"
    return False, "comptage d'Elliott non valide"


def c_rsi_div(F: Feat):
    lows = [p for p in F.piv if p.kind == "L" and p.pos >= F.n - 60]
    if len(lows) < 2:
        return False, "pas assez de creux"
    p1, p2 = lows[-2], lows[-1]
    if p2.pos - p1.pos < 5 or p2.pos < F.n - 20:
        return False, "creux trop proches/anciens"
    r1, r2 = float(F.rsi_s.iloc[p1.pos]), float(F.rsi_s.iloc[p2.pos])
    regular = p2.price < p1.price - 0.1 * F.a and r2 > r1 + 1.0
    hidden = p2.price > p1.price + 0.1 * F.a and r2 < r1 - 1.0
    if regular or hidden:
        return True, ("divergence classique" if regular else "divergence cachée")
    return False, "pas de divergence"


def c_break_retest(F: Feat):
    n, a = F.n, F.a
    tops = sorted((p for p in F.piv if p.kind == "H" and n - 90 <= p.pos <= n - 1 - PIVOT_N - 3),
                  key=lambda p: -p.pos)
    for p in tops:
        H = p.price
        broke = np.flatnonzero(F.c[p.pos + 1:] > H + 0.1 * a)
        if broke.size == 0:
            continue
        j = p.pos + 1 + int(broke[0])
        if j < n - BREAK_LB or F.c[j:].min() < H - 0.5 * a:
            continue
        retests = [k for k in range(j + 1, n) if F.l[k] <= H + 0.35 * a and F.c[k] >= H - 0.15 * a]
        if not retests or retests[-1] < n - RETEST_LB:
            continue
        if F.c[-1] > H and F.c[-1] > F.o[-1]:
            F.info["break"] = H
            return True, f"cassure {F.px(H)} + retest"
    return False, "pas de cassure+retest"


def c_support_resistance(F: Feat):
    a = F.a
    recent_low = float(F.l[-RETEST_LB:].min())
    sup = [(p, s) for p, s in F.levels if s >= STRONG_LEVEL]
    sup += [(v, STRONG_LEVEL) for k, v in F.sess.items() if k in ("PDL", "ASIA_L")]
    for p, s in sup:
        if abs(recent_low - p) <= 0.35 * a and F.c[-1] >= p - 0.2 * a:
            F.info["support"] = p
            return True, f"support {F.px(p)} (force {s})"
    return False, "pas de support proche"


def c_risk_reward(F: Feat):
    t = F.trade
    if t is None:
        return False, F.info.get("trade_err", "trade non constructible")
    if not t["path_ok"]:
        return False, f"obstacle avant TP1 ({F.px(t['r_near'])})"
    return True, f"R/R 1:{t['rr1']:.1f} (TP1) · 1:{t['rr2']:.1f} (TP2)"


def trigger_candle(F: Feat) -> bool:
    rng = F.h[-1] - F.l[-1]
    return bool(F.c[-1] > F.o[-1] and F.c[-1] > F.c[-2] and rng > 0 and (F.c[-1] - F.l[-1]) / rng >= 0.5)


# Ordre important : sweep / OB / FVG alimentent le calcul du SL.
CONFLUENCE_FUNCS = [
    ("structure", c_structure), ("multi_tf", c_multi_tf), ("session", c_session), ("news", c_news),
    ("liquidity", c_liquidity), ("order_block", c_order_block), ("fvg", c_fvg),
    ("fibonacci", c_fibonacci), ("elliott", c_elliott), ("rsi_div", c_rsi_div),
    ("break_retest", c_break_retest), ("support_resistance", c_support_resistance),
]


# ======================================================================
# 6. CONSTRUCTION DU TRADE  (SL structurel, TP1/TP2, R/R)
# ======================================================================
def build_trade(F: Feat) -> Optional[dict]:
    a, entry = F.a, float(F.c[-1])
    refs = [v for v in (F.info.get("ob", (None,))[0], F.info.get("sweep")) if v is not None]
    if not refs and "fvg" in F.info:
        refs = [F.info["fvg"][0]]
    if not refs:
        lows = [p.price for p in F.zz if p.kind == "L"]
        refs = [lows[-1]] if lows else [float(F.l[-8:].min())]
    ref = min(refs)
    if ref >= entry:
        F.info["trade_err"] = "invalidation au-dessus du prix"
        return None
    sl = ref - SL_BUFFER_ATR * a
    risk = entry - sl
    if risk < SL_MIN_ATR * a:
        sl, risk = entry - SL_MIN_ATR * a, SL_MIN_ATR * a
    if risk > SL_MAX_ATR * a:
        F.info["trade_err"] = f"SL trop large ({risk / PIP:.0f} pips)"
        return None
    d1 = max(TP1_R * risk, MIN_TP1_PIPS * PIP)
    d2 = max(TP2_R * risk, 1.6 * d1)
    d3 = max(TP3_R * risk, 1.5 * d2)
    res = [p for p, s in F.levels if s >= STRONG_LEVEL and p > entry + 0.2 * a]
    res += [v for k, v in F.sess.items() if k in ("PDH", "ASIA_H") and v > entry + 0.2 * a]
    r_near = min(res) if res else None
    path_ok = r_near is None or (r_near - entry) >= 0.95 * d1
    return dict(entry=entry, sl=sl, tp1=entry + d1, tp2=entry + d2, tp3=entry + d3, risk=risk,
                rr1=d1 / risk, rr2=d2 / risk, rr3=d3 / risk, path_ok=path_ok, r_near=r_near)


# ======================================================================
# 7. MOTEUR
# ======================================================================
def analyze(ltf, mtf, htf, now, direction: str, events) -> Optional[dict]:
    sgn = 1 if direction == "long" else -1
    if sgn == -1:
        ltf, mtf, htf = mirror(ltf), mirror(mtf), mirror(htf)
    F = Feat(ltf, mtf, htf, sgn, now, events)
    if not np.isfinite(F.a) or F.a <= 0:
        return None
    res = {k: fn(F) for k, fn in CONFLUENCE_FUNCS}
    F.trade = build_trade(F)
    res["risk_reward"] = c_risk_reward(F)
    trig = trigger_candle(F)
    count = sum(1 for ok, _ in res.values() if ok)
    gates = all(res[k][0] for k in GATES) and trig
    trade = None
    if F.trade:                      # on repasse en vrais prix (sens vente = signe inversé)
        trade = {k: (sgn * v if k in ("entry", "sl", "tp1", "tp2", "tp3") else v) for k, v in F.trade.items()
                 if k != "r_near"}
    return dict(direction=direction, count=count, results=res, trigger=trig, gates=gates, trade=trade)


def evaluate(setup: Setup, frames: dict, T: pd.Timestamp, events) -> tuple[Optional[dict], list[dict]]:
    """Analyse à l'instant T (bougies closes uniquement). Retourne (signal ou None, détails des 2 sens)."""
    ltf, mtf, htf = (asof(frames[tf], tf, T).tail(n) for tf, n in
                     ((setup.ltf, OUTPUTSIZE[setup.ltf]), (setup.mtf, OUTPUTSIZE[setup.mtf]),
                      (setup.htf, OUTPUTSIZE[setup.htf])))
    if len(ltf) < MIN_BARS["ltf"] or len(mtf) < MIN_BARS["mtf"] or len(htf) < MIN_BARS["htf"]:
        return None, []
    details = [r for r in (analyze(ltf, mtf, htf, T, d, events) for d in ("long", "short")) if r]
    valid = [r for r in details if r["gates"] and r["count"] >= MIN_CONFLUENCES and r["trade"]]
    if not valid:
        return None, details
    valid.sort(key=lambda r: -r["count"])
    if len(valid) == 2 and valid[0]["count"] == valid[1]["count"]:
        return None, details          # signaux contradictoires : on se tait
    return valid[0], details


def make_signal(setup: Setup, T: pd.Timestamp, r: dict) -> dict:
    t = r["trade"]
    ok = [k for k in CONFLUENCE_KEYS if r["results"][k][0]]
    return dict(id=f"{setup.name}-{r['direction']}-{T.strftime('%Y%m%d%H%M')}", setup=setup.name,
                dir=r["direction"], entry=t["entry"], sl=t["sl"], tp1=t["tp1"], tp2=t["tp2"], tp3=t["tp3"],
                sl_now=t["sl"], risk=t["risk"], rr1=t["rr1"], rr2=t["rr2"], rr3=t["rr3"], t_open=T.isoformat(), **{"from": T.isoformat()},
                status="open", r=None, count=r["count"], ok=ok,
                ko=[k for k in CONFLUENCE_KEYS if k not in ok])


# ======================================================================
# 8. SUIVI  (TP1 -> SL à l'entrée, puis TP2 / stop à l'entrée)
# ======================================================================
def advance(sig: dict, o: float, h: float, l: float, c: float) -> Optional[str]:
    """Applique une bougie au signal (3 positions, risque total = 1R, soit 1/3 R chacune).
    open -> TP1 (pos.1 close, SL des autres à l'entrée) -> TP2 (pos.2 close) -> TP3 (pos.3 close).
    Cas ambigu (stop et TP dans la même bougie) -> le pire est supposé."""
    long = sig["dir"] == "long"
    up = (lambda lvl: h >= lvl) if long else (lambda lvl: l <= lvl)
    down = (lambda lvl: l <= lvl) if long else (lambda lvl: h >= lvl)
    r1, r2, r3 = (sig[k] / N_POS for k in ("rr1", "rr2", "rr3"))
    st = sig["status"]
    if st == "open":
        if down(sig["sl"]):
            sig.update(status="closed", r=-1.0)
            return "SL"
        if up(sig["tp1"]):
            sig.update(status="tp1", sl_now=sig["entry"])
            return "TP1"
    elif st == "tp1":
        if down(sig["entry"]):
            sig.update(status="closed", r=r1)
            return "BE1"
        if up(sig["tp2"]):
            sig.update(status="tp2")
            return "TP2"
    elif st == "tp2":
        if down(sig["entry"]):
            sig.update(status="closed", r=r1 + r2)
            return "BE2"
        if up(sig["tp3"]):
            sig.update(status="closed", r=r1 + r2 + r3)
            return "TP3"
    return None


def banked(sig: dict) -> float:
    """Gain déjà encaissé selon les TP touchés (utilisé à l'expiration)."""
    got = {"tp1": sig["rr1"], "tp2": sig["rr1"] + sig["rr2"]}.get(sig["status"], 0.0)
    return got / N_POS


def track(sig: dict, c15: pd.DataFrame, now: pd.Timestamp) -> list[str]:
    """Fait avancer un signal sur les bougies M15 (y compris celle en cours). Retourne les événements."""
    events: list[str] = []
    step = pd.Timedelta(minutes=15)
    for ts, row in c15[c15.index >= pd.Timestamp(sig["from"])].iterrows():
        ev = advance(sig, row["open"], row["high"], row["low"], row["close"])
        if ev or ts + step <= now:
            sig["from"] = (ts + step).isoformat()
        if ev:
            events.append(ev)
        if sig["status"] == "closed":
            break
    if sig["status"] != "closed" and now - pd.Timestamp(sig["t_open"]) > pd.Timedelta(hours=max_age_h(sig["setup"])):
        sig.update(status="closed", r=banked(sig))
        events.append("EXP")
    return events


# ======================================================================
# 9. TELEGRAM & MESSAGES
# ======================================================================
def side_txt(sig: dict) -> str:
    return tt("buy") if sig["dir"] == "long" else tt("sell")


def fmt_signal(sig: dict) -> str:
    long = sig["dir"] == "long"
    pips = lambda v: f"{abs(v - sig['entry']) / PIP:.0f}"  # noqa: E731
    ok = ", ".join(label(k) for k in sig["ok"])
    ko = ", ".join(label(k) for k in sig["ko"]) or "—"
    t = pd.Timestamp(sig["t_open"]).strftime("%d/%m %H:%M")
    return (f"{'🟢' if long else '🔴'} <b>{side_txt(sig)} XAU/USD</b> · {sig['setup']}\n"
            f"{tt('entry')} : <b>{sig['entry']:.2f}</b>\n"
            f"SL : {sig['sl']:.2f}  ({pips(sig['sl'])} pips)\n"
            f"TP1 : {sig['tp1']:.2f}  ({pips(sig['tp1'])} pips) · 1:{sig['rr1']:.1f}\n"
            f"TP2 : {sig['tp2']:.2f}  ({pips(sig['tp2'])} pips) · 1:{sig['rr2']:.1f}\n"
            f"TP3 : {sig['tp3']:.2f}  ({pips(sig['tp3'])} pips) · 1:{sig['rr3']:.1f}\n"
            f"{tt('split')}\n"
            f"{tt('conf')} : <b>{sig['count']}/{len(CONFLUENCE_KEYS)}</b>\n"
            f"✅ {ok}\n❌ {ko}\n🕒 {t} UTC")


def fmt_event(sig: dict, ev: str) -> str:
    r = sig["r"] if sig.get("r") is not None else 0.0
    return tt(ev).format(side=side_txt(sig), tf=sig["setup"], entry=f"{sig['entry']:.2f}",
                         tp2=f"{sig['tp2']:.2f}", tp3=f"{sig['tp3']:.2f}", r=f"{r:+.1f}".lstrip("+"),
                         h=f"{max_age_h(sig['setup']):.0f}")


def send(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if DRY or not token or not chat:
        print("----- [TELEGRAM, non envoyé] -----\n" + text + "\n----------------------------------", flush=True)
        return
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20,
                      json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True})
    if not r.ok:
        raise RuntimeError(f"Telegram a refusé le message : {r.status_code} {r.text[:200]}")


# ======================================================================
# 10. ÉTAT  (state.json, versionné par le workflow)
# ======================================================================
CORE_KEYS = (("active", []), ("history", []), ("last_signal", {}), ("health", {}))
CACHE_KEYS = (("last_eval", {}), ("calendar", {}), ("daily", {}))


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def load_state() -> dict:
    core, cache = _read(STATE_PATH), _read(CACHE_PATH)
    st = {k: core.get(k, d) for k, d in CORE_KEYS}
    st.update({k: cache.get(k, d) for k, d in CACHE_KEYS})
    return st


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def save_state(st: dict) -> None:
    """state.json ne change que quand un signal naît/évolue -> pas de commit inutile."""
    st["history"] = st["history"][-100:]
    _write(STATE_PATH, {k: st[k] for k, _ in CORE_KEYS})
    _write(CACHE_PATH, {k: st[k] for k, _ in CACHE_KEYS})


def refresh_calendar(st: dict, now: pd.Timestamp) -> Optional[list[pd.Timestamp]]:
    """Annonces à fort impact USD. None = calendrier indisponible (on ne signale rien par prudence)."""
    cal = st["calendar"]
    age = (now - pd.Timestamp(cal["fetched"])) if cal.get("fetched") else None
    if age is None or age > pd.Timedelta(hours=4):
        try:
            r = requests.get(CALENDAR_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            evs = []
            for e in r.json():
                if e.get("country") in NEWS_CURRENCIES and e.get("impact") in NEWS_IMPACTS:
                    evs.append(pd.Timestamp(e["date"]).tz_convert("UTC").isoformat())
            cal.update(fetched=now.isoformat(), events=evs)
        except Exception as ex:  # noqa: BLE001
            log("calendrier KO :", ex)
            if age is None or age > pd.Timedelta(hours=36):
                return None
    return [pd.Timestamp(e) for e in cal.get("events", [])]


def warn_once(st: dict, msg: str, now: pd.Timestamp) -> None:
    last = st["health"].get("last_warn")
    if last and now - pd.Timestamp(last) < pd.Timedelta(hours=6):
        return
    st["health"]["last_warn"] = now.isoformat()
    send(tt("warn").format(msg=msg))


# ======================================================================
# 11. CYCLE LIVE
# ======================================================================
def closes_to_eval(setup: Setup, last_eval: Optional[str], now: pd.Timestamp) -> list[pd.Timestamp]:
    m = eval_step(setup)
    T = now.floor(f"{m}min")
    out = []
    while len(out) < 3 and (last_eval is None or T > pd.Timestamp(last_eval)):
        out.append(T)
        if last_eval is None:
            break
        T -= pd.Timedelta(minutes=m)
    return sorted(out)


def run_live(now: Optional[pd.Timestamp] = None) -> None:
    st = load_state()
    now = now or pd.Timestamp.now(tz="UTC")
    if market_closed(now):
        log("marché fermé — rien à faire")
        return
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY manquante")
    try:
        frames = fetch_all(key)
    except Exception as e:  # noqa: BLE001
        warn_once(st, f"données indisponibles ({e})", now)
        if not DRY:
            save_state(st)
        raise
    c15 = frames["15min"]

    # 1) Suivi des signaux ouverts (TP1 -> SL à l'entrée, etc.)
    for sig in st["active"]:
        for ev in track(sig, c15, now):
            send(fmt_event(sig, ev))
            log(f"{sig['id']} -> {ev}")
        if sig["status"] == "closed":
            st["history"].append({k: sig[k] for k in ("id", "setup", "dir", "t_open", "r")})
    st["active"] = [s for s in st["active"] if s["status"] != "closed"]

    # 2) Nouvelles analyses
    events = refresh_calendar(st, now)
    for setup in SETUPS:
        closes = closes_to_eval(setup, st["last_eval"].get(setup.name), now)
        for T in closes:
            sig_r, details = evaluate(setup, frames, T, events)
            if details:
                d = max(details, key=lambda x: x["count"])
                note_daily(st, now, setup.name, d)
                miss = [label(k) for k in CONFLUENCE_KEYS if not d["results"][k][0]]
                log(f"{setup.name} {T:%d/%m %H:%M} meilleur sens={d['direction']} {d['count']}/13 "
                    f"gardes={'OK' if d['gates'] else 'KO'} déclencheur={'OK' if d['trigger'] else 'KO'} "
                    f"manquantes: {', '.join(miss)}")
            if not sig_r:
                continue
            sig = make_signal(setup, T, sig_r)
            key_cd = f"{setup.name}:{sig['dir']}"
            cool = st["last_signal"].get(key_cd)
            if cool and T - pd.Timestamp(cool) < pd.Timedelta(minutes=COOLDOWN_BARS * TF_MIN[setup.ltf]):
                log("signal ignoré (cooldown)")
                continue
            if any(a["status"] == "open" for a in st["active"]):
                log("signal ignoré (un trade encore à risque est suivi ; on attend son TP1)")
                continue
            px = float(c15["close"].iloc[-1])
            way = 1 if sig["dir"] == "long" else -1
            drift = (px - sig["entry"]) * way
            if drift > MAX_DRIFT_R * sig["risk"] or (px - sig["sl"]) * way <= 0:
                log("signal périmé (le prix a déjà trop bougé)")
                continue
            send(fmt_signal(sig))
            st["active"].append(sig)
            st["last_signal"][key_cd] = T.isoformat()
            log(f"SIGNAL {sig['id']} envoyé")
        if closes:
            st["last_eval"][setup.name] = closes[-1].isoformat()

    daily_recap(st, now)
    if not DRY:
        save_state(st)


def note_daily(st: dict, now: pd.Timestamp, setup: str, d: dict) -> None:
    """Statistiques du jour (pour le récap du soir)."""
    day = now.strftime("%Y-%m-%d")
    dl = st["daily"]
    if dl.get("day") != day:
        dl.clear()
        dl.update(day=day, evals=0, best=0, best_txt="", signals=0)
    dl["evals"] += 1
    if d["count"] > dl["best"]:
        miss = [label(k) for k in CONFLUENCE_KEYS if not d["results"][k][0]]
        side = tt("buy") if d["direction"] == "long" else tt("sell")
        dl.update(best=d["count"], best_txt=f"{side} {setup} · manquait : {', '.join(miss[:5])}")


def daily_recap(st: dict, now: pd.Timestamp) -> None:
    """Un message par soir (après 21h UTC) pour prouver que le bot tourne."""
    dl = st["daily"]
    day = now.strftime("%Y-%m-%d")
    if now.hour < 21 or dl.get("day") != day or dl.get("sent"):
        return
    sigs = sum(1 for s in st["active"] + st["history"] if s.get("t_open", "").startswith(day))
    send(f"🌙 <b>Récap du jour XAU/USD</b>\n"
         f"Analyses : {dl['evals']} · signaux envoyés : {sigs}\n"
         f"Meilleur score : {dl['best']}/13 (seuil : {MIN_CONFLUENCES})\n"
         f"{dl['best_txt']}")
    dl["sent"] = True


# ======================================================================
# 12. BACKTEST  (mêmes règles que le live, sans calendrier d'annonces)
# ======================================================================
def run_backtest(days: int, mins: Optional[list[int]] = None) -> None:
    global MIN_CONFLUENCES
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY manquante")
    frames = fetch_all(key, {"15min": 5000, "1h": 1500, "4h": 800, "1day": 400, "1week": 300})
    c15 = frames["15min"]
    start = max(c15.index[-1] - pd.Timedelta(days=days), c15.index[0] + pd.Timedelta(days=10))
    period = f"Période : {start:%d/%m} → {c15.index[-1]:%d/%m/%Y}"
    if not mins:
        run_backtest_on(frames, start)
        send(LAST_REPORT[-1] + "\n" + period)
        return
    lines = [f"📊 <b>Comparaison backtest XAU/USD</b>\n{period}\n"]
    for m in mins:
        MIN_CONFLUENCES = m
        tr = run_backtest_on(frames, start, verbose=False)
        lines.append(summary_line(m, tr))
    lines.append("\n<i>R = risque d'un trade. Sans spread ni filtre d'annonces. Passé ≠ futur.</i>")
    send("\n".join(lines))


def run_backtest_h4(mins: list[int]) -> None:
    """Backtest du setup H4 seul sur ~3 ans (bougies H4 ; suivi bougie par bougie H4, pire cas)."""
    global MIN_CONFLUENCES
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY manquante")
    frames = {tf: fetch_series(tf, key, n) for tf, n in (("4h", 5000), ("1day", 1300), ("1week", 300))}
    trades_by = {m: [] for m in mins}
    h4 = H4_SETUP
    df = frames["4h"]
    step = pd.Timedelta(hours=4)
    start_i = OUTPUTSIZE["4h"] + 10
    for m in mins:
        MIN_CONFLUENCES = m
        cur, last = None, None
        for i in range(start_i, len(df)):
            ts = df.index[i]
            T = ts + step
            if cur:
                row = df.iloc[i]
                ev = advance(cur, row["open"], row["high"], row["low"], row["close"])
                if ev in ("TP1", "TP2", "TP3"):
                    cur["best"] = int(ev[-1])
                if cur["status"] != "closed" and T - pd.Timestamp(cur["t_open"]) > pd.Timedelta(hours=max_age_h("H4")):
                    cur.update(status="closed", r=banked(cur))
                if cur["status"] == "closed":
                    trades_by[m].append(cur)
                    cur = None
                continue
            if T.weekday() >= 5 or not (6 <= T.hour <= 22):
                continue
            if last is not None and T - last < pd.Timedelta(minutes=COOLDOWN_BARS * 240):
                continue
            sig_r, _ = evaluate(h4, frames, T, [])
            if sig_r:
                cur, last = make_signal(h4, T, sig_r), T
        log(f"H4 {m}/13 : {len(trades_by[m])} trades")
    first = df.index[start_i]
    years = (df.index[-1] - first).days / 365.25
    lines = [f"📊 <b>Backtest H4 XAU/USD</b>\nPériode : {first:%d/%m/%Y} → {df.index[-1]:%d/%m/%Y} (~{years:.1f} ans)\n"]
    lines += [summary_line(m, trades_by[m]) for m in mins]
    lines.append("\n<i>Suivi sur bougies H4 (pire cas si SL et TP dans la même bougie). "
                 "Sans spread ni filtre d'annonces. Passé ≠ futur.</i>")
    send("\n".join(lines))


def run_backtest_m30(mins: list[int]) -> None:
    """Backtest du setup M30 seul (~5 mois) : analyse à chaque clôture M30 en session, suivi bougie M30 (pire cas)."""
    global MIN_CONFLUENCES
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY manquante")
    st_ = M30_SETUP
    frames = {}
    for tf, n in (("30min", 5000), ("2h", 2500), ("1day", 500)):
        frames[tf] = fetch_series(tf, key, n)
        time.sleep(1.5)
    df = frames["30min"]
    step = pd.Timedelta(minutes=30)
    start_i = OUTPUTSIZE["30min"] + 10
    trades_by = {m: [] for m in mins}
    for m in mins:
        MIN_CONFLUENCES = m
        cur, last = None, None
        for i in range(start_i, len(df)):
            T = df.index[i] + step
            if cur:
                row = df.iloc[i]
                ev = advance(cur, row["open"], row["high"], row["low"], row["close"])
                if ev in ("TP1", "TP2", "TP3"):
                    cur["best"] = int(ev[-1])
                if cur["status"] != "closed" and T - pd.Timestamp(cur["t_open"]) > pd.Timedelta(hours=max_age_h("M30")):
                    cur.update(status="closed", r=banked(cur))
                if cur["status"] == "closed":
                    trades_by[m].append(cur)
                    cur = None
                continue
            if not in_session(T)[0]:
                continue
            if last is not None and T - last < pd.Timedelta(minutes=COOLDOWN_BARS * 30):
                continue
            sig_r, _ = evaluate(st_, frames, T, [])
            if sig_r:
                cur, last = make_signal(st_, T, sig_r), T
        log(f"M30 {m}/13 : {len(trades_by[m])} trades")
    first = df.index[start_i]
    months = (df.index[-1] - first).days / 30.4
    lines = [f"📊 <b>Backtest M30 XAU/USD</b>\nPériode : {first:%d/%m/%Y} → {df.index[-1]:%d/%m/%Y} (~{months:.0f} mois)\n"]
    lines += [summary_line(m, trades_by[m]) for m in mins]
    lines.append("\n<i>Confirmations H2 + journalier. Suivi sur bougies M30 (pire cas). "
                 "Sans spread ni filtre d'annonces. Passé ≠ futur.</i>")
    send("\n".join(lines))


def summary_line(m: int, trades: list[dict]) -> str:
    if not trades:
        return f"<b>{m}/13</b> : aucun signal"
    rs = np.array([t["r"] for t in trades], dtype=float)
    eq = np.cumsum(rs)
    dd = float((np.maximum.accumulate(eq) - eq).max())
    sl = sum(1 for t in trades if t["r"] == -1.0)
    tp3 = sum(1 for t in trades if t.get("best", 0) >= 3)
    return (f"<b>{m}/13</b> : {len(trades)} trades · gagnants {(rs > 0).mean():.0%} · "
            f"TP3 {tp3} · SL {sl} · total {rs.sum():+.1f}R · pire série {dd:.1f}R")


def run_backtest_on(frames: dict, start: pd.Timestamp, verbose: bool = True) -> list[dict]:
    c15 = frames["15min"]
    step = pd.Timedelta(minutes=15)
    trades: list[dict] = []
    active: list[dict] = []
    last_sig: dict[str, pd.Timestamp] = {}
    times = [t for t in c15.index if t >= start]
    for k, ts in enumerate(times):
        T = ts + step                                  # clôture de cette bougie M15
        if active:
            row = c15.loc[ts]
            for cur in active:
                if pd.Timestamp(cur["t_open"]) > ts:    # signal émis après cette bougie
                    continue
                ev = advance(cur, row["open"], row["high"], row["low"], row["close"])
                if ev in ("TP1", "TP2", "TP3"):
                    cur["best"] = int(ev[-1])
                if cur["status"] != "closed" and T - pd.Timestamp(cur["t_open"]) > pd.Timedelta(hours=max_age_h(cur["setup"])):
                    cur.update(status="closed", r=banked(cur))
            trades += [c for c in active if c["status"] == "closed"]
            active = [c for c in active if c["status"] != "closed"]
        if any(c["status"] == "open" for c in active):  # un trade encore à risque : on attend son TP1
            continue
        if not in_session(T)[0]:
            continue
        for setup in SETUPS:
            m = TF_MIN[setup.ltf]
            if (int(T.timestamp()) // 60) % eval_step(setup) != 0:    # UT d'entrée pas encore close
                continue
            sig_r, _ = evaluate(setup, frames, T, [])
            if not sig_r:
                continue
            sig = make_signal(setup, T, sig_r)
            kc = f"{setup.name}:{sig['dir']}"
            if kc in last_sig and T - last_sig[kc] < pd.Timedelta(minutes=COOLDOWN_BARS * m):
                continue
            last_sig[kc] = T
            active.append(sig)
            break
        if verbose and k % 500 == 0:
            log(f"backtest {k}/{len(times)} · {len(trades)} trades")
    trades += active                                # trades non résolus en fin de période : non comptés
    trades = [t for t in trades if t["r"] is not None]
    trades_txt = report(trades, verbose)
    LAST_REPORT.append(trades_txt)
    return trades


def report(trades: list[dict], verbose: bool = True) -> str:
    if not trades:
        txt = "📊 <b>Backtest XAU/USD</b>\nAucun signal sur la période (règles très sélectives)."
        print(txt)
        return txt
    rs = np.array([t["r"] for t in trades], dtype=float)
    n = len(trades)
    reach = lambda lvl: sum(1 for t in trades if t.get("best", 0) >= lvl)  # noqa: E731
    eq = np.cumsum(rs)
    dd = float((np.maximum.accumulate(eq) - eq).max())
    txt = (f"📊 <b>Backtest XAU/USD</b> ({n} signaux, 3 positions chacun)\n"
           f"TP1 touché : {reach(1)}/{n} · TP2 : {reach(2)}/{n} · TP3 : {reach(3)}/{n}\n"
           f"SL plein : {sum(1 for t in trades if t['r'] == -1.0)}/{n}\n"
           f"Signaux gagnants : {(rs > 0).mean():.0%}\n"
           f"R moyen : {rs.mean():+.2f} · R total : {rs.sum():+.1f} · drawdown max : {dd:.1f}R\n"
           f"<i>Sans spread ni filtre d'annonces. Passé ≠ futur.</i>")
    print(txt)
    return txt


# ======================================================================
# 13. CLI
# ======================================================================
def main() -> int:
    global DRY, MIN_CONFLUENCES
    ap = argparse.ArgumentParser(description="Bot de signaux XAU/USD")
    ap.add_argument("--dry-run", action="store_true", help="n'envoie rien, n'écrit pas l'état")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--days", type=int, default=40)
    ap.add_argument("--min", type=int, help="surcharge MIN_CONFLUENCES")
    ap.add_argument("--compare", help="backtest comparatif, ex. 10,9,8")
    ap.add_argument("--backtest-h4", action="store_true", help="backtest H4 seul sur ~3 ans")
    ap.add_argument("--backtest-m30", action="store_true", help="backtest M30 seul sur ~5 mois")
    args = ap.parse_args()
    DRY = args.dry_run
    if args.min:
        MIN_CONFLUENCES = args.min
    if args.test_telegram:
        send(tt("test"))
        return 0
    if args.backtest_m30:
        run_backtest_m30([int(x) for x in (args.compare or "10,9,8").split(",")])
        return 0
    if args.backtest_h4:
        run_backtest_h4([int(x) for x in (args.compare or "10,9,8").split(",")])
        return 0
    if args.backtest:
        run_backtest(args.days, [int(x) for x in args.compare.split(",")] if args.compare else None)
        return 0
    run_live()
    return 0


if __name__ == "__main__":
    sys.exit(main())
