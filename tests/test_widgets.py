"""Widget behaviour that needs a real Qt widget, run on the offscreen platform."""
from __future__ import annotations

import os
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # no screen needed

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QWidget

from cctv_wall.i18n import Translator
from cctv_wall.models import TILES_LIMIT, Workspace
from cctv_wall.ui.ai_feed_editor import _CodePicker
from cctv_wall.ui.ai_panel import _camera_colour
from cctv_wall.ui.navigation import SiteNavigation, apply_order, grouped_sites
from cctv_wall.ui.site_commands import delete_items


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class TestCodePicker:
    def test_kinds_side_by_side_are_not_cut_short(self):
        _app()
        picker = _CodePicker(Translator("zh_TW"), "-", "", beside_key=QWidget())
        picker.set_fields({"vdType": [("1", "公車"), ("6", "大卡車"), ("7", "腳踏車")]})
        picker.set_choice("vdType", ["1"])
        values = picker._values
        metrics = values.fontMetrics()
        for row in range(values.count()):
            item = values.item(row)
            assert item.sizeHint().width() > metrics.horizontalAdvance(item.text())
        assert picker.values() == ["1"]

    def test_choosing_a_field_by_hand_lists_its_kinds(self):
        """The list follows the operator's choice (activated); a combo box being torn down also
        reports an index change, and refilling the deleted list then crashed the process."""
        _app()
        picker = _CodePicker(Translator("zh_TW"), "-", "")
        picker.set_fields({"vdType": [("1", "公車"), ("6", "大卡車")], "eventType": [("4", "停等")]})
        picker.set_choice("", [])
        assert picker._values.count() == 0
        index = picker._key.findData("vdType")
        picker._key.setCurrentIndex(index)
        picker._key.activated.emit(index)
        assert picker._values.count() == 2


class TestCameraColours:
    def test_a_page_never_shows_two_tiles_in_one_colour(self):
        for shown in (4, 8, 9, TILES_LIMIT):
            assert len({_camera_colour(index, shown) for index in range(shown)}) == shown


class _FirstEntryMenu(QMenu):
    """Patching exec on QMenu itself does not reach the C++ call; a Python subclass does."""

    def exec(self, *_arguments):
        self.actions()[0].trigger()


class TestSiteGroups:
    """Sites named "縣市－區" fold under their city, and the search box narrows the list."""

    NAMES = ("台中市－中區", "1N1", "台中市－東區", "新北市－板橋區")

    def _navigation(self, active: str = "台中市－東區"):
        _app()
        workspace = Workspace.from_raw({"last_site": active, "sites": [
            {"name": name, "cameras": [{"name": f"{name} 路口{camera}", "url": f"rtsp://10.0.{site}.{camera}/s"}
                                       for camera in (1, 2)]}
            for site, name in enumerate(self.NAMES)]})
        moves: list = []
        navigation = SiteNavigation(lambda _name: None, lambda: None, lambda _a, _s: None,
                                    Translator("en"), lambda _s, _c: None, moves.append,
                                    lambda _a, _s, _i: None, lambda _picked: None)
        navigation.set_workspace(workspace)
        return navigation, navigation._sites, moves

    @staticmethod
    def _top(tree) -> list[str]:
        return [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())]

    def test_a_shared_prefix_makes_a_group_and_a_lone_one_does_not(self):
        assert grouped_sites(self.NAMES) == [("台中市", ["台中市－中區", "台中市－東區"]),
                                             (None, ["1N1"]), (None, ["新北市－板橋區"])]

    def test_groups_start_folded_except_the_one_on_screen(self):
        _navigation, tree, _moves = self._navigation()
        assert self._top(tree) == ["台中市", "1N1", "新北市－板橋區"]
        city = tree.topLevelItem(0)
        assert city.isExpanded() and [city.child(i).text(0) for i in range(2)] == ["中區", "東區"]
        assert city.child(1).toolTip(0).startswith("台中市－東區\n")
        assert tree.currentItem() is city.child(1)
        navigation, tree, _moves = self._navigation(active="1N1")
        assert not tree.topLevelItem(0).isExpanded()

    def test_search_keeps_matches_with_their_path_and_clearing_restores_the_folding(self):
        navigation, tree, _moves = self._navigation(active="1N1")
        navigation._search.setText("東區")
        city = tree.topLevelItem(0)
        assert not city.isHidden() and city.isExpanded()
        assert city.child(0).isHidden() and not city.child(1).isHidden()
        assert not city.child(1).child(0).isHidden()          # a matching site keeps its cameras
        assert tree.topLevelItem(1).isHidden() and tree.topLevelItem(2).isHidden()
        navigation._search.setText("路口2")                     # cameras match by their own name
        assert not city.child(0).child(1).isHidden() and city.child(0).child(0).isHidden()
        navigation._search.clear()
        assert not any(row.isHidden() for row in navigation._rows())
        assert not city.isExpanded()                           # folded again, as before the search

    def test_alt_arrows_move_a_site_inside_its_group_or_past_a_whole_group(self):
        navigation, tree, moves = self._navigation()
        navigation._move_site("台中市－東區", -1)
        assert [name for name, _cameras in moves[-1]] == ["台中市－東區", "台中市－中區", "1N1", "新北市－板橋區"]
        navigation._move_site("台中市－中區", -1)                 # already first in its group
        navigation._move_site("1N1", -1)                         # up past the whole 台中市 group
        assert [name for name, _cameras in moves[-1]] == ["1N1", "台中市－中區", "台中市－東區", "新北市－板橋區"]
        assert len(moves) == 2


class TestSitePicking:
    """Ctrl and Shift on the main window's site list work as they do in the settings window."""

    def _navigation(self):
        _app()
        workspace = Workspace.from_raw({"sites": [
            {"name": name, "cameras": [{"url": f"rtsp://10.0.{site}.{camera}/s"} for camera in (1, 2, 3)]}
            for site, name in enumerate(("A", "B"))]})
        picks: list[tuple] = []
        self.deleted: list[tuple] = []
        # Like the window: a moved workspace is saved and handed straight back to the list.
        navigation = SiteNavigation(lambda _name: None, lambda: None, lambda _a, _s: None,
                                    Translator("en"), lambda _s, _c: None,
                                    lambda order: navigation.set_workspace(apply_order(navigation._workspace, order)),
                                    lambda _a, _s, _i: None, picks.append,
                                    lambda sites, cameras: self.deleted.append((sites, cameras)))
        navigation.resize(260, 600)
        navigation.set_workspace(workspace)
        navigation.show()
        navigation.activateWindow()   # shortcuts only reach an active window
        QTest.qWaitForWindowActive(navigation)
        return navigation, navigation._sites, picks

    def test_hovering_shows_the_whole_site_and_camera_name(self):
        # 側欄窄時名稱會被截成「…」，滑鼠移上去要看得到完整名稱。
        _navigation, tree, _picks = self._navigation()
        assert tree.topLevelItem(0).toolTip(0) == "A\n3 cameras configured"
        assert tree.topLevelItem(0).child(0).toolTip(0) == "rtsp://10.0.0.1/s"

    def test_alt_arrows_move_the_selected_cameras_together(self):
        navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(0).child(0), Qt.KeyboardModifier.ControlModifier)
        self._click(tree, tree.topLevelItem(0).child(1), Qt.KeyboardModifier.ControlModifier)
        tree.setFocus()
        QTest.keyClick(tree, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        hosts = [camera.label.split("/")[2] for camera in navigation._workspace.site("A").cameras]
        assert hosts == ["10.0.0.3", "10.0.0.1", "10.0.0.2"]
        assert navigation._selected_cameras() == (("A", 1), ("A", 2))   # still selected: press again
        QTest.keyClick(tree, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)   # already at the bottom
        assert navigation._selected_cameras() == (("A", 1), ("A", 2))

    def test_folding_everything_leaves_the_wall_alone(self):
        """Collapsing a site moves the current row from its hidden camera to the site; the list
        must not report that as a pick, or the wall would jump to that site."""
        navigation, tree, _picks = self._navigation()
        tree.setCurrentItem(tree.topLevelItem(1).child(0))
        changes = []
        tree.currentItemChanged.connect(lambda *_items: changes.append(1))
        QTest.keyClick(navigation, Qt.Key.Key_Left,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        assert not any(tree.topLevelItem(i).isExpanded() for i in range(tree.topLevelItemCount()))
        assert changes == []
        tree.toggle_fold()
        assert all(tree.topLevelItem(i).isExpanded() for i in range(tree.topLevelItemCount()))

    def test_alt_arrows_move_the_current_site(self):
        navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(1))
        tree.setFocus()
        QTest.keyClick(tree, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert navigation._workspace.site_names == ("B", "A")

    def test_delete_hands_the_selection_to_the_window(self):
        _navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(0).child(2), Qt.KeyboardModifier.ControlModifier)
        self._click(tree, tree.topLevelItem(1).child(0), Qt.KeyboardModifier.ControlModifier)
        tree.setFocus()
        QTest.keyClick(tree, Qt.Key.Key_Delete)
        assert self.deleted == [((), (("A", 2), ("B", 0)))]

    def test_a_reorder_keeps_what_the_list_does_not_know_about(self):
        """The list's copy of the workspace lags the window's (here: the site on screen and the
        page size); a move must reorder the window's workspace, not hand the old copy back."""
        listed = Workspace.from_raw({"sites": [{"name": "A"}, {"name": "B"}], "last_site": "A"})
        current = listed.with_last_site("B").with_tiles_per_page(9)
        moved = apply_order(current, (("B", ()), ("A", ())))
        assert moved.site_names == ("B", "A")
        assert (moved.active_site.name, moved.tiles_per_page) == ("B", 9)
        assert apply_order(current, (("A", ()),)) is None   # a list out of date changes nothing

    def test_delete_items_asks_once_then_removes_sites_and_cameras(self):
        _app()
        workspace = Workspace.from_raw({"sites": [
            {"name": name, "cameras": [{"url": f"rtsp://10.0.{site}.{camera}/s"} for camera in (1, 2, 3)]}
            for site, name in enumerate(("A", "B", "C"))]})
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        with mock.patch.object(QMessageBox, "question", return_value=no) as asked:
            assert delete_items(None, workspace, Translator("en"), ["C"], [("A", 0)]) is None
        assert asked.call_count == 1
        with mock.patch.object(QMessageBox, "question", return_value=yes):
            updated = delete_items(None, workspace, Translator("en"), ["C"], [("A", 0), ("A", 2)])
        assert updated.site_names == ("A", "B")
        assert [camera.label for camera in updated.site("A").cameras] == ["rtsp://10.0.0.2/s"]

    def test_right_click_on_another_site_neither_switches_nor_connects(self):
        navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(0))
        chosen: list[str] = []
        navigation._on_site_selected = chosen.append
        point = tree.visualItemRect(tree.topLevelItem(1)).center()
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, point)
        with mock.patch("cctv_wall.ui.navigation.QMenu", _FirstEntryMenu):
            navigation._show_context_menu(point)
        assert chosen == [] and tree.currentItem() is tree.topLevelItem(0)

    @staticmethod
    def _click(tree, item, modifier=Qt.KeyboardModifier.NoModifier):
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, modifier,
                         tree.visualItemRect(item).center())

    def test_shift_selects_the_range_across_sites(self):
        navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(0).child(1))
        self._click(tree, tree.topLevelItem(1).child(0), Qt.KeyboardModifier.ShiftModifier)
        assert navigation._selected_cameras() == (("A", 1), ("A", 2), ("B", 0))

    def test_ctrl_on_a_site_toggles_all_its_cameras(self):
        navigation, tree, _picks = self._navigation()
        self._click(tree, tree.topLevelItem(1).child(2), Qt.KeyboardModifier.ControlModifier)
        self._click(tree, tree.topLevelItem(0), Qt.KeyboardModifier.ControlModifier)
        assert navigation._selected_cameras() == (("A", 0), ("A", 1), ("A", 2), ("B", 2))
        self._click(tree, tree.topLevelItem(0), Qt.KeyboardModifier.ControlModifier)
        assert navigation._selected_cameras() == (("B", 2),)

    def test_selecting_does_not_play_until_the_menu_says_so(self):
        navigation, tree, picks = self._navigation()
        first, last = tree.topLevelItem(0).child(0), tree.topLevelItem(1).child(1)
        self._click(tree, first, Qt.KeyboardModifier.ControlModifier)
        self._click(tree, last, Qt.KeyboardModifier.ControlModifier)
        assert picks == []
        point = tree.visualItemRect(last).center()
        # The right-click itself must leave the selection alone; the menu is stubbed to pick
        # its first entry instead of waiting for a user.
        with mock.patch("cctv_wall.ui.navigation.QMenu", _FirstEntryMenu):
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, point)
            navigation._show_context_menu(point)
        assert picks[-1] == (("A", 0), ("B", 1))


class TestControlBar:
    def _bar(self, width: int):
        from cctv_wall.ui.control_bar import ControlBar
        _app()
        window = QWidget()
        callbacks = {name: (lambda *_args: None) for name in (
            "on_toggle_sidebar", "on_previous_page", "on_next_page", "on_tiles_changed", "on_language",
            "on_theme", "on_fill", "on_strict_sync", "on_ai_panel", "on_stats", "on_stats_corner",
            "on_reset_layout", "on_logs")}
        bar = ControlBar(Translator("en"), Workspace.from_raw({}), window, **callbacks)
        bar.show_status(["A site name far too long to fit in a narrow bar"], 1, 4, 0, 1)
        # A child, as in the window: a top-level bar would be held at its layout's minimum width.
        bar.setParent(window)
        window.resize(1800, 100)
        window.show()   # a hidden widget gets its resize event only when shown
        bar.resize(width, 56)
        return window, bar

    def test_a_wide_bar_shows_everything(self):
        _window, bar = self._bar(1600)
        assert not any(widget.isHidden() for widget in bar._foldable)
        assert bar._overflow_button.isHidden() and not bar._resource_status.isHidden()

    def test_a_narrow_bar_folds_the_least_needed_buttons_into_the_menu(self):
        # 視窗窄時按鈕不能疊在一起：先藏 CPU／記憶體文字，再把最少用的按鈕依序收進「⋯」。
        _window, bar = self._bar(1600)
        bar.resize(bar._required_width() - 120, 56)   # 120 px short of showing everything
        assert bar._required_width() <= bar.width()
        assert bar._resource_status.isHidden() and not bar._overflow_button.isHidden()
        folded = [widget for widget in bar._foldable if widget.isHidden()]
        assert folded == list(bar._foldable[:len(folded)]) and folded   # least needed go first
        bar._fill_overflow_menu()
        assert len(bar._overflow_menu.actions()) == len(folded)
        assert bar._site_title.overflows                                 # the name scrolls instead
