"""Check real Qt widget geometry on laptop and full-HD AIO windows."""
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QPushButton, QScrollArea

from test_specim_monitor_ui import monitoring, qt, window


@pytest.fixture(scope="module", autouse=True)
def app_fonts(qt):
    # The offscreen platform on Windows defaults to a fixed-width fallback.
    original = qt.font()
    font_dir = Path(__file__).resolve().parents[1] / "src/ui/fonts"
    fonts = [QFontDatabase.addApplicationFont(str(path)) for path in font_dir.glob("*")]
    font = QFont("Poppins")
    font.setLetterSpacing(QFont.PercentageSpacing, 98)
    qt.setFont(font)
    yield
    qt.setFont(original)
    for font_id in fonts:
        if font_id >= 0:
            QFontDatabase.removeApplicationFont(font_id)


def settle(qt):
    for _ in range(5):
        qt.processEvents()


def show_page(window, qt, index, size):
    window.showNormal()
    settle(qt)
    window.resize(*size)
    window.children_widget.main_tab.setCurrentIndex(index)
    settle(qt)
    assert window.size().toTuple() == size


def fully_visible(widget):
    area = widget.visibleRegion().boundingRect()
    assert widget.isVisible() and area == widget.rect(), (widget.text(), area, widget.rect())
    assert widget.fontMetrics().horizontalAdvance(widget.text()) <= widget.contentsRect().width(), widget.text()


@pytest.mark.parametrize("size", [(1264, 640), (1280, 720), (1366, 768), (1600, 900), (1920, 1080)])
def test_monitor_controls_and_counters_fit(window, qt, size):
    show_page(window, qt, 1, size)
    page = window.pages.monitoring_page
    page.lumo_ip_label.setText("IP: 192.168.100.128")
    page.lumo_device_label.setText("Device: FX10+")
    page.on_lumo_scan_status("GigE 카메라 연결 중")
    settle(qt)
    scroll = page.main_widget.findChild(QScrollArea)
    for button in page.main_widget.findChildren(QPushButton):
        fully_visible(button)
    for label in (page.lumo_ip_label, page.lumo_device_label, page.lumo_status_label, page.total_count):
        fully_visible(label)
    assert scroll.horizontalScrollBar().maximum() == 0
    assert scroll.verticalScrollBar().maximum() == 0
    hyper, rgb = page.hyper_camera, page.rgb_cameras[0]
    assert hyper.mapTo(window, QPoint()).x() < rgb.mapTo(window, QPoint()).x()
    assert rgb.mapTo(window, QPoint()).x() < page.stats_frame.mapTo(window, QPoint()).x()
    assert page.start_all_btn.y() == page.snapshot_btn.y()
    assert page.lumo_check_btn.y() == page.lumo_stop_scan_btn.y()


def test_plc_status_and_image_remain_visible_when_resized(window, qt):
    show_page(window, qt, 1, (1920, 1080))
    page = window.pages.monitoring_page
    view = page.hyper_camera
    view.set_hyperspectral_display_mode("inference")
    view.start_camera()
    view.process_hyperspectral_inference(dict(width=1024, height=32, data_body=bytes(1024 * 32 * 3)))
    picture = view.hyper_widget.view
    view.fps_label.setText("RX: 120.0 fps | UI: 30.0 fps | skip: 1234")
    for size in ((1920, 1080), (1280, 720), (1264, 640), (1600, 900), (1920, 1080)):
        window.resize(*size)
        page.on_lumo_inference_status("raw · 객체 6 · PLC 모의")
        settle(qt)
        fully_visible(view.inference_status_label)
        fully_visible(view.fps_label)
        fully_visible(view.resolution)
        image = picture.mapFromScene(view.hyper_widget.img_item.sceneBoundingRect()).boundingRect()
        assert not image.isEmpty() and picture.viewport().rect().contains(image), (size, image)
        page.on_lumo_inference_status("reflectance · 객체 14 · PLC 중단 · 펄스 전송 중 상태 변경 또는 지연")
        settle(qt)
        status = view.inference_status_label
        assert status.visibleRegion().boundingRect() == status.rect()
        assert status.height() >= status.heightForWidth(status.width())
        scroll = page.main_widget.findChild(QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == scroll.verticalScrollBar().maximum() == 0
    view.stop_camera()


@pytest.mark.parametrize("backend", ["gige", "sdk", "breeze"])
def test_camera_settings_buttons_only_need_vertical_scrolling(window, qt, backend):
    show_page(window, qt, 2, (1280, 720))
    settings = window.pages.settings_page
    settings.btn_group.button(4).click()
    tab = settings.camera_tab
    if backend != "breeze":
        tab.hyper_mode.setCurrentIndex(tab.hyper_mode.findData("spectral_runtime"))
        tab.camera_backend.setCurrentIndex(tab.camera_backend.findData(backend))
    settle(qt)
    scroll = tab.findChild(QScrollArea)
    for size in ((1280, 720), (1920, 1080), (1264, 640), (1366, 768)):
        window.resize(*size)
        settle(qt)
        assert scroll.horizontalScrollBar().maximum() == 0
        if backend == "gige":
            assert tab.reference_btn.isVisible() and tab.plc_button.isVisible()
        for button in scroll.widget().findChildren(QPushButton):
            if button.isVisible():
                scroll.verticalScrollBar().setValue(button.mapTo(scroll.widget(), QPoint()).y() - 30)
                settle(qt)
                fully_visible(button)
        assert tab.model_bundle_path.width() >= 350
        if size == (1920, 1080):
            assert tab.model_bundle_path.width() == 600
            assert tab.model_bundle_path.mapTo(tab, QPoint()).x() < tab.width() // 3
