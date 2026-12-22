"""Layout and playback options — the behaviour behind the picture."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from cctv_wall import layout, vlc_runtime
from cctv_wall.performance import media_options_for
from cctv_wall.player import input_kbps

RTSP_URL = "rtsp://10.0.0.5:554/stream1"
HLS_URL = "https://example.test/live.m3u8"


MIN = (960, 600)


class TestWindowGeometry:
    SCREEN = (0, 0, 1920, 1040)

    def test_a_sensible_saved_window_is_kept(self):
        assert layout.window_geometry((100, 80, 1280, 800), self.SCREEN, MIN) == (100, 80, 1280, 800)

    def test_a_flat_saved_window_opens_at_the_default_size_centred(self):
        # 舊版開啟時把每格調成 16:9，3x2 的格子會留下約 2.5:1 的扁長視窗。
        assert layout.window_geometry((0, 0, 1586, 632), self.SCREEN, MIN) == (192, 104, 1536, 832)

    def test_no_record_or_a_lost_monitor_opens_at_the_default_size(self):
        assert layout.window_geometry(None, (1920, 0, 1280, 1000), MIN) == (2048, 100, 1024, 800)

    def test_the_default_never_goes_below_the_minimum_or_off_the_screen(self):
        assert layout.window_geometry(None, (0, 0, 1000, 640), MIN) == (20, 20, 960, 600)
        assert layout.window_geometry((0, 0, 2400, 1300), (0, 0, 900, 560), MIN) == (0, 0, 900, 560)


class TestCaptionSize:
    def test_a_long_name_fills_the_width_share(self):
        from cctv_wall.ui.wall import caption_pixel_size
        # 1000 px wide at 100 px; the wall is 1000 x 1000: 88% of the width is 880 px.
        assert caption_pixel_size(1000, 140, 100, 1000, 1000) == 88

    def test_a_short_name_stops_at_the_height_share(self):
        from cctv_wall.ui.wall import caption_pixel_size
        # Two characters would need 440 px to span 88% of 1000; 45% of 600 high caps it at 270 / 1.4.
        assert caption_pixel_size(200, 140, 100, 1000, 600) == 192

    def test_nothing_measured_keeps_the_reference_size(self):
        from cctv_wall.ui.wall import caption_pixel_size
        assert caption_pixel_size(0, 0, 100, 1000, 600) == 100


class TestGrid:
    @pytest.mark.parametrize("count,shape", [
        (0, (0, 0)), (2, (1, 2)), (5, (2, 3)), (10, (3, 4)),
    ])
    def test_shapes_are_roughly_square(self, count, shape):
        assert layout.grid_shape(count) == shape

    def test_every_grid_has_room_for_its_tiles(self):
        for count in range(1, 40):
            rows, columns = layout.grid_shape(count)
            assert rows * columns >= count


class TestGridStep:
    """放大或選取時用方向鍵移動：4×4 格，索引 0–15。"""

    @pytest.mark.parametrize("index,step,target", [
        (5, -4, 1), (5, 4, 9), (5, -1, 4), (5, 1, 6),   # 上下左右
        (3, 1, 4),                                       # 行尾接下一列開頭
        (15, 1, 15), (0, -1, 0), (1, -4, 1),             # 頁邊停住
    ])
    def test_moves_on_a_full_page(self, index, step, target):
        assert layout.grid_step(index, 16, step) == target

    def test_down_into_the_empty_part_of_a_short_last_row_stays(self):
        assert layout.grid_step(11, 14, 4) == 11


class TestPaging:
    @pytest.mark.parametrize("total,per_page,expected", [
        (0, 4, 1), (4, 4, 1), (5, 4, 2),
    ])
    def test_page_counts(self, total, per_page, expected):
        assert layout.page_count(total, per_page) == expected

    def test_page_slice_selects_the_right_window(self):
        cameras = list(range(10))
        assert cameras[layout.page_slice(0, 4)] == [0, 1, 2, 3]
        assert cameras[layout.page_slice(2, 4)] == [8, 9]

    def test_page_beyond_the_end_is_empty_not_an_error(self):
        assert list(range(4))[layout.page_slice(9, 4)] == []

    def test_clamp_keeps_the_page_in_range(self):
        assert layout.clamp_page(9, 5, 4) == 1
        assert layout.clamp_page(-3, 5, 4) == 0

    def test_zero_tiles_per_page_is_rejected(self):
        with pytest.raises(ValueError, match="per_page"):
            layout.page_count(1, 0)


class TestPlaybackOptions:
    def test_rtsp_streams_are_forced_over_tcp(self):
        assert ":rtsp-tcp" in media_options_for(RTSP_URL)

    def test_non_rtsp_streams_are_not(self):
        assert ":rtsp-tcp" not in media_options_for(HLS_URL)

    def test_rtsp_frame_buffer_holds_large_keyframes(self):
        # live555's 250 000-byte default truncates high-resolution keyframes.
        sizes = [int(option.split("=")[1]) for option in media_options_for(RTSP_URL)
                 if option.startswith(":rtsp-frame-buffer-size=")]
        assert sizes and sizes[0] > 250_000


class TestBitrate:
    def test_rtsp_falls_back_to_the_demuxer_counter(self):
        # Measured on a live camera: input_bitrate stays 0, demux_bitrate ~0.0667 bytes/ms.
        assert input_kbps(SimpleNamespace(input_bitrate=0.0, demux_bitrate=0.0667)) == 534

    def test_input_counter_wins_when_libvlc_reports_it(self):
        assert input_kbps(SimpleNamespace(input_bitrate=0.25, demux_bitrate=0.2)) == 2000


class TestBundledVlc:
    """vlc_runtime only does something inside a PyInstaller bundle."""

    def test_does_nothing_when_not_frozen(self, monkeypatch):
        monkeypatch.delattr("sys._MEIPASS", raising=False)
        assert vlc_runtime.configure() is None

    def test_ignores_a_bundle_without_libvlc(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
        (tmp_path / vlc_runtime.BUNDLE_SUBDIRECTORY).mkdir()
        assert vlc_runtime.bundled_vlc_dir() is None

    def test_points_python_vlc_at_the_bundled_library(self, monkeypatch, tmp_path):
        bundled = tmp_path / vlc_runtime.BUNDLE_SUBDIRECTORY
        (bundled / vlc_runtime.PLUGINS_SUBDIRECTORY).mkdir(parents=True)
        (bundled / vlc_runtime.LIBRARY_NAME).write_bytes(b"")
        monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
        for name in ("PYTHON_VLC_LIB_PATH", "PYTHON_VLC_MODULE_PATH", "VLC_PLUGIN_PATH"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(os, "add_dll_directory", lambda _path: None, raising=False)

        assert vlc_runtime.configure() == bundled
        assert os.environ["PYTHON_VLC_LIB_PATH"] == str(bundled / vlc_runtime.LIBRARY_NAME)
        assert os.environ["VLC_PLUGIN_PATH"].endswith(vlc_runtime.PLUGINS_SUBDIRECTORY)
