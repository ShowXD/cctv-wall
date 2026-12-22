"""主視窗的鍵盤瀏覽：方向鍵選取／切換放大、Enter 放大、Tab 切換地點（offscreen Qt）。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # 不需要螢幕也能建立 widget

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from cctv_wall.models import Workspace
from cctv_wall.player import NullPlayerFactory
from cctv_wall.ui.app import MainWindow


def _window() -> MainWindow:
    _ = QApplication.instance() or QApplication([])
    workspace = Workspace.from_raw({"tiles_per_page": 4, "sites": [
        {"name": "A", "cameras": [{"url": f"rtsp://10.0.0.{camera}/s"} for camera in (1, 2, 3, 4)]},
        {"name": "Empty", "cameras": []},
        {"name": "B", "cameras": [{"url": f"rtsp://10.0.1.{camera}/s"} for camera in (1, 2)]}]})
    return MainWindow(workspace, lambda *_flags: NullPlayerFactory(), lambda _workspace: None)


def _press(window: MainWindow, key: Qt.Key, modifiers=Qt.KeyboardModifier.NoModifier) -> bool:
    return window._handle_wall_key(QKeyEvent(QEvent.Type.KeyPress, key, modifiers))


def _host(camera) -> str:
    return camera.label.split("/")[2]


class TestKeyboardNavigation:
    def test_arrows_move_the_grid_selection_and_enter_enlarges_it(self):
        window = _window()
        _press(window, Qt.Key.Key_Right)                       # first press: the first tile
        assert _host(window._wall.selected_camera) == "10.0.0.1"
        _press(window, Qt.Key.Key_Down)                        # 2×2: down is the third camera
        assert _host(window._wall.selected_camera) == "10.0.0.3"
        _press(window, Qt.Key.Key_Return)
        assert _host(window._focused_camera) == "10.0.0.3"
        window.shutdown(persist=False)

    def test_arrows_switch_the_enlarged_camera_and_stop_at_the_page_edge(self):
        window = _window()
        window._toggle_camera_focus(window._wall.cameras[0])
        _press(window, Qt.Key.Key_Right)
        _press(window, Qt.Key.Key_Down)
        assert _host(window._focused_camera) == "10.0.0.4"
        _press(window, Qt.Key.Key_Right)
        assert _host(window._focused_camera) == "10.0.0.4"
        window.shutdown(persist=False)

    def test_tab_while_enlarged_skips_empty_sites_and_enlarges_the_first_camera(self):
        window = _window()
        window._toggle_camera_focus(window._wall.cameras[1])
        _press(window, Qt.Key.Key_Tab)
        assert window._active_site_name == "B" and _host(window._focused_camera) == "10.0.1.1"
        _press(window, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        assert window._active_site_name == "A" and _host(window._focused_camera) == "10.0.0.1"
        window.shutdown(persist=False)

    def test_reconnect_redoes_the_whole_page_or_only_the_enlarged_camera(self):
        window = _window()
        calls: list = []
        window._show_current_page = lambda: calls.append("page")
        window._wall.reconnect_camera = lambda camera: calls.append(_host(camera))
        window._reconnect()
        window._toggle_camera_focus(window._wall.cameras[2])
        window._reconnect()
        assert calls == ["page", "10.0.0.3"]
        window.shutdown(persist=False)

    def test_every_site_change_drops_the_site_name_but_opening_does_not(self):
        window = _window()
        shown: list[str] = []
        window._wall.show_caption = shown.append
        window._reconnect()                                    # same site again: no caption
        _press(window, Qt.Key.Key_Tab)                         # grid: next site
        window._on_site_selected("B")                          # a click in the side list
        window._toggle_camera_focus(window._wall.cameras[0])
        _press(window, Qt.Key.Key_Tab)                         # enlarged: once, not twice
        assert shown == ["Empty", "B", "A"]
        window.shutdown(persist=False)

    def test_a_camera_change_within_the_site_names_the_camera_small(self):
        window = _window()
        named: list[str] = []
        window._wall.show_camera_caption = named.append
        cameras = window._wall.cameras
        window._toggle_camera_focus(cameras[0])                # enlarge
        _press(window, Qt.Key.Key_Right)                       # enlarged: the next camera
        window._on_camera_selected("A", cameras[3])           # a click on a camera of this site
        window._toggle_camera_focus(window._focused_camera)    # back to the grid: nothing
        window._on_camera_selected("B", window._workspace.site("B").cameras[0])   # another site: named big only
        _press(window, Qt.Key.Key_Tab)                         # Tab enlarged: named big only
        assert [name.split("/")[2] for name in named] == ["10.0.0.1", "10.0.0.2", "10.0.0.4"]
        window.shutdown(persist=False)

    def test_tab_on_the_grid_switches_site_without_enlarging(self):
        window = _window()
        _press(window, Qt.Key.Key_Tab)
        assert window._active_site_name == "Empty" and window._focused_camera is None
        window.shutdown(persist=False)
