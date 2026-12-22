"""掉線重連的退避節奏，以及畫格下方 AI 結果條的重繪成本。

退避只測與 Qt 無關的計數邏輯：這裡要守住的規則是「多久重試一次」，不是 widget 行為。
"""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # 不需要螢幕也能建立 widget

from PySide6.QtWidgets import QApplication

from cctv_wall.i18n import Translator
from cctv_wall.models import Camera
from cctv_wall.player import NullPlayerFactory, PlaybackState, PlaybackStats
from cctv_wall.ui.view_mode import ViewMode
from cctv_wall.ui.wall import (DEAD_STATES, HANDOFF_LEAD_SECONDS, MAX_RECONNECT_BACKOFF_TICKS, QUIET_GRACE_TICKS, WallView, _AiLine, _Tile,
                               _due_for_retry, _release_detached, stats_text)


def _tile() -> _Tile:
    # view 在這些測試裡不會被觸碰，所以不需要真的 Qt widget。
    return _Tile(view=None, log_label="camera-1")


def _retry_ticks(count: int) -> list[bool]:
    """連續 count 次稽核中，哪幾次真的觸發重連。"""
    tile = _tile()
    return [_due_for_retry(tile) for _ in range(count)]


class TestBackoff:
    def test_gaps_between_attempts_grow(self):
        # 第一次立刻重試，之後間隔 1、2、4 次稽核（5、10、20 秒）。
        assert _retry_ticks(9) == [True, False, True, False, False,
                                   True, False, False, False]

    def test_the_gap_stops_growing_at_the_ceiling(self):
        tile = _tile()
        for _ in range(60):
            _due_for_retry(tile)
        assert tile.backoff_ticks == MAX_RECONNECT_BACKOFF_TICKS

    def test_recovery_makes_the_next_outage_reconnect_at_once(self):
        tile = _tile()
        for _ in range(20):
            _due_for_retry(tile)
        tile.reset_backoff()
        assert _due_for_retry(tile) is True


class TestReleaseDetached:
    def test_a_surface_qt_already_destroyed_at_quit_is_not_an_error(self):
        # 關閉程式時 Qt 可能先刪掉無 parent 的畫格，背景釋放執行緒不能因此丟例外。
        def gone():
            raise RuntimeError("Internal C++ object (VideoTile) already deleted.")
        released = []
        tile = _Tile(view=SimpleNamespace(deleteLater=gone), log_label="camera-1",
                     player=SimpleNamespace(release=lambda: released.append(True)))
        _release_detached([tile])
        assert released == [True] and tile.player is None


class TestFocusSaving:
    """放大單台一段時間後，其他畫面暫停（連線保持）；還原或改看別台時恢復。"""

    def _wall(self) -> tuple[WallView, list[Camera]]:
        _ = QApplication.instance() or QApplication([])
        wall = WallView(NullPlayerFactory(), 4, Translator("en"), on_focus=lambda _camera: None,
                        on_health_change=lambda: None, on_stream_change=lambda _camera, _stream: None)
        cameras = [Camera(url=f"rtsp://192.0.2.{index}/s") for index in (1, 2, 3)]
        wall.show_page(cameras)
        while wall._pending_starts:
            wall._start_next()
        return wall, cameras

    @staticmethod
    def _paused(wall: WallView) -> list[bool]:
        return [tile.player.paused for tile in wall._tiles]

    def test_hidden_cameras_pause_after_the_delay_and_resume_on_restore(self):
        wall, cameras = self._wall()
        wall.focus_camera(cameras[1])
        assert wall._saving_timer.isActive() and self._paused(wall) == [False, False, False]
        wall._pause_hidden()                      # the delay ran out
        assert self._paused(wall) == [True, False, True]
        wall.focus_camera(cameras[0])             # watching another one resumes it at once
        assert self._paused(wall) == [False, False, False]
        wall._pause_hidden()
        wall.restore_grid()
        assert self._paused(wall) == [False, False, False] and not wall._saving_timer.isActive()
        wall.stop()

    def test_zero_never_pauses(self):
        wall, cameras = self._wall()
        wall.set_focus_saving(0)
        wall.focus_camera(cameras[1])
        assert not wall._saving_timer.isActive()
        wall.stop()


class TestDeadStates:
    def test_every_other_state_triggers_a_reconnect(self):
        """OPENING 不算斷線：低階電腦連線慢，重連會打斷一個其實正在成功的協商。"""
        assert DEAD_STATES == {PlaybackState.ERROR, PlaybackState.ENDED, PlaybackState.IDLE}


class TestOutageNotice:
    def _message(self, tile: _Tile, retried: bool) -> str:
        stub = SimpleNamespace(_translator=Translator("en"))
        return WallView._outage_message(stub, tile, "no_video", retried)

    def test_a_waiting_tile_names_itself_and_its_countdown(self):
        tile = _tile()
        tile.ticks_until_retry = 4
        message = self._message(tile, retried=False)
        assert message.startswith("camera-1\n")
        assert "20s" in message

    def test_a_tile_being_retried_says_so_instead(self):
        assert "Reconnecting" in self._message(_tile(), retried=True)


class TestQuietReconnect:
    """有些來源固定週期結束串流：曾有畫面的格子立刻靜默重連，靜默重連也失敗才顯示提示。"""

    def _wall(self) -> tuple[WallView, NullPlayerFactory]:
        _ = QApplication.instance() or QApplication([])
        factory = NullPlayerFactory()
        wall = WallView(factory, 4, Translator("en"), on_focus=lambda _camera: None,
                        on_health_change=lambda: None, on_stream_change=lambda _camera, _stream: None)
        wall.show_page([Camera(url="rtsp://192.0.2.1/s")])
        while wall._pending_starts:
            wall._start_next()
        return wall, factory

    def test_a_stream_that_ends_after_playing_reconnects_without_a_notice(self):
        wall, factory = self._wall()
        tile = wall._tiles[0]
        wall.audit_now()
        tile.player.reported_state = PlaybackState.ENDED
        wall.audit_now()
        assert len(factory.players) == 2 and tile.reconnects == 1
        assert tile.view._notice.isHidden()
        wall.stop()

    def test_the_notice_shows_once_the_quiet_attempt_fails_too(self):
        wall, factory = self._wall()
        tile = wall._tiles[0]
        wall.audit_now()
        factory._state = PlaybackState.ENDED
        tile.player.reported_state = PlaybackState.ENDED
        wall.audit_now()                          # quiet reconnect, but it ends again
        for _ in range(QUIET_GRACE_TICKS):        # it still gets time to come back
            wall.audit_now()
            assert tile.view._notice.isHidden() and len(factory.players) == 2
        wall.audit_now()
        assert not tile.view._notice.isHidden()
        wall.stop()

    def test_a_slow_quiet_reconnect_that_plays_within_the_grace_stays_silent(self):
        wall, factory = self._wall()
        tile = wall._tiles[0]
        wall.audit_now()
        factory._state = PlaybackState.IDLE       # libvlc reports IDLE right after play()
        tile.player.reported_state = PlaybackState.ENDED
        wall.audit_now()
        wall.audit_now()
        tile.player.reported_state = PlaybackState.PLAYING
        wall.audit_now()
        tile.player.reported_state = PlaybackState.ENDED   # the next period ends: quiet again
        wall.audit_now()
        assert tile.view._notice.isHidden() and len(factory.players) == 3
        wall.stop()

    def test_the_shortest_session_that_ended_is_the_lifetime(self):
        # 台中市 MJPEG 有些台每次撐 30～50 秒不等：一次就學，取最短，第二輪起就換手。
        tile = _tile()
        tile.learn_lifetime(33.0)
        assert tile.lifetime == 33.0
        tile.learn_lifetime(50.0)
        assert tile.lifetime == 33.0
        tile.learn_lifetime(31.0)
        assert tile.lifetime == 31.0
        other = _tile()
        other.learn_lifetime(5.0)                     # too short to hand over in time
        other.learn_lifetime(900.0)                   # long-lived: reconnecting is rare enough
        assert other.lifetime is None

    def test_the_next_connection_opens_under_the_picture_and_takes_over_at_its_first_frame(self):
        wall, factory = self._wall()
        tile = wall._tiles[0]
        first_player, first_surface = tile.player, tile.view.surface
        tile.lifetime = 30.0
        due_after = 30.0 - HANDOFF_LEAD_SECONDS
        tile.started_at = time.monotonic() - due_after + 3.0
        wall._advance_handoffs()
        assert len(factory.players) == 1              # not due yet
        tile.started_at = time.monotonic() - due_after - 1.0
        wall._advance_handoffs()
        assert tile.standby is factory.players[1] and tile.player is first_player
        first_player.reported_state = PlaybackState.ENDED
        wall.audit_now()                              # the handover is on its way: no notice
        assert tile.view._notice.isHidden() and len(factory.players) == 2
        wall._advance_handoffs()
        assert tile.player is factory.players[1] and tile.standby is None
        assert tile.view.surface is not first_surface and first_surface.isHidden()
        wall.stop()

    def test_a_tile_that_never_played_shows_the_notice_at_once(self):
        tile = _tile()
        assert tile.take_quiet_reconnect() is False
        tile.mark_playing()
        assert tile.take_quiet_reconnect() is True
        assert tile.take_quiet_reconnect() is False


class TestAiLine:
    def test_a_lit_line_is_not_restyled_by_each_new_result(self):
        # 每次 setStyleSheet 都會重新解析全站樣式表；AI 端每秒送好幾筆，低階電腦會吃不消。
        _app = QApplication.instance() or QApplication([])   # 變數撐住它，widget 才能存在
        line = _AiLine()
        styled = []
        line.setStyleSheet = lambda sheet: styled.append(sheet)
        line.show_result("12:00:00  a", "#e5534b")
        line.show_result("12:00:01  b", "#e5534b")
        line.show_result("12:00:02  c", "#e5534b")
        assert len(styled) == 1 and line.text() == "12:00:02  c"
        line.show_result("12:00:03  d", "#3fb950")   # 換顏色就要重設
        assert len(styled) == 2


class TestStatsText:
    def test_the_frame_rate_needs_two_samples(self):
        # 第一次取樣還算不出每秒幀數，顯示「—」而不是一個不正確的數字。
        t = Translator("en")
        first = PlaybackStats(1920, 1080, 100, 2, 2048)
        assert "— fps" in stats_text(t, first, None, 0.0, 0)
        later = PlaybackStats(1920, 1080, 130, 3, 2048)
        assert stats_text(t, later, first, 2.0, 1) == (
            "1920×1080 · 15.0 fps · dropped 3 · 2048 kbps · reconnects 1")

    def test_no_picture_yet_has_no_size(self):
        assert stats_text(Translator("en"), PlaybackStats(0, 0, 0, 0, 0), None, 0.0, 0).startswith("—")


class TestViewMode:
    def test_the_default_shows_every_piece_of_chrome(self):
        view = ViewMode()
        assert view.chrome_visible and not view.grips_visible

    def test_filling_the_wall_hides_chrome_and_shows_the_grips(self):
        view = ViewMode().toggle_filled()
        assert view.filled and not view.chrome_visible and view.grips_visible

    def test_fullscreen_hides_chrome_without_the_grips(self):
        view = ViewMode().enter_fullscreen(was_maximized=True)
        assert not view.chrome_visible and not view.grips_visible

    def test_leaving_fullscreen_returns_to_a_normal_wall(self):
        assert ViewMode().enter_fullscreen(False).exit_fullscreen() == ViewMode()

    def test_leaving_fullscreen_while_filled_stays_immersive(self):
        view = ViewMode().toggle_filled().enter_fullscreen(False).exit_fullscreen()
        assert view.filled and not view.chrome_visible and view.grips_visible
