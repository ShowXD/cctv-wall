"""格子算術：幾列幾欄，以及一頁放得下哪幾支攝影機。

刻意不碰 Qt，所以排版規則不用開視窗就能測試。
分頁是為了效能：低階電腦只解碼目前這一頁的格子。
"""
from __future__ import annotations

import math

# 開啟時沿用上次的視窗大小；比這更扁（例如舊版自動調成每格 16:9 留下的）就改用預設大小。
MAX_WINDOW_ASPECT = 2.0
DEFAULT_WINDOW_SHARE = 0.8   # 預設視窗佔螢幕可用範圍的比例


def grid_shape(tile_count: int) -> tuple[int, int]:
    """接近正方形的 (列數, 欄數)；欄數不會少於列數。"""
    if tile_count <= 0:
        return (0, 0)
    columns = math.ceil(math.sqrt(tile_count))
    return (math.ceil(tile_count / columns), columns)


def grid_step(index: int, count: int, step: int) -> int:
    """方向鍵在本頁格子間移動：左右步長 ±1（行尾接下一列開頭），上下步長 ±欄數；超出本頁就停在原地。"""
    target = index + step
    return target if 0 <= target < count else index


def window_geometry(saved: tuple[int, int, int, int] | None, available: tuple[int, int, int, int],
                    minimum: tuple[int, int]) -> tuple[int, int, int, int]:
    """開啟時的視窗 (x, y, 寬, 高)：上次的大小合理就沿用，否則以螢幕可用範圍的一定比例置中。

    saved 是 None 表示沒有紀錄，或紀錄的位置已不在任何螢幕上。
    """
    (area_x, area_y, area_w, area_h), (minimum_w, minimum_h) = available, minimum
    if saved is not None:
        _, _, width, height = saved
        if (height > 0 and width / height <= MAX_WINDOW_ASPECT
                and width <= area_w and height <= area_h):
            return saved
    width = min(max(round(area_w * DEFAULT_WINDOW_SHARE), minimum_w), area_w)
    height = min(max(round(area_h * DEFAULT_WINDOW_SHARE), minimum_h), area_h)
    return area_x + (area_w - width) // 2, area_y + (area_h - height) // 2, width, height


def page_count(total: int, per_page: int) -> int:
    """需要幾頁；至少 1 頁，介面才有東西可顯示。"""
    if per_page <= 0:
        raise ValueError("per_page must be positive")
    return max(1, math.ceil(total / per_page))


def clamp_page(page: int, total: int, per_page: int) -> int:
    return max(0, min(page, page_count(total, per_page) - 1))


def page_slice(page: int, per_page: int) -> slice:
    """這一頁對應攝影機清單的哪一段。"""
    if page < 0:
        raise ValueError("page must not be negative")
    if per_page <= 0:
        raise ValueError("per_page must be positive")
    start = page * per_page
    return slice(start, start + per_page)
