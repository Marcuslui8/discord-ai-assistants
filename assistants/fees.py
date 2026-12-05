"""台股賣出成本估算：讓未實現損益和券商 App（已扣預估賣出費用）一致。

賣出費用 = 手續費（成交金額 × 費率 × 折扣，四捨五入，最低 N 元）
         + 證交稅（個股 0.3%、ETF 0.1%、債券 ETF 免稅，四捨五入）
（四捨五入是用玉山證券 App 的實際數字反推的，7 檔誤差都在 ±2 元內。）
美股不計（各券商差異大，且多為零手續費）。
"""
from __future__ import annotations

import math


def _round(x: float) -> int:
    return math.floor(x + 0.5)


def tw_tax_rate(symbol: str) -> float:
    if symbol.startswith("00"):
        return 0.0 if symbol.endswith("B") else 0.001  # 債券 ETF（代號結尾 B）免證交稅
    return 0.003


def sell_cost(symbol: str, market: str, value: float, settings) -> float:
    if market != "TW" or value <= 0:
        return 0.0
    fee = max(_round(value * settings.tw_fee_rate * settings.tw_fee_discount), settings.tw_min_fee)
    tax = _round(value * tw_tax_rate(symbol))
    return float(fee + tax)
