"""
로거 클래스를 싱글톤으로
"""
import inspect
import platform
import re
from typing import Callable
from PySide6.QtCore import QDateTime

class Logger:
    """싱글톤 로거 클래스"""
    _instance = None
    _log_callback: Callable = None
    _last_logs: dict[tuple, QDateTime] = {}
    _throttle_ms = 2000

    @classmethod
    def get_instance(cls):
        """싱글톤을 위한 get instance"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def set_callback(cls, callback):
        """UI의 로그 콜백 설정"""
        cls._log_callback = callback

    @classmethod
    def log(cls, message, skip_frames=1, *, ui_message=None):
        """로그 메시지 출력"""
        # 호출 위치 정보 (skip_frames만큼 거슬러 올라감)
        frame = inspect.currentframe()
        for _ in range(skip_frames):
            frame = frame.f_back

        os_name = platform.system()
        sep = '\\' if os_name == "Windows" else '/'
        filename = frame.f_code.co_filename.split(sep)[-1]
        lineno = frame.f_lineno
        funcname = frame.f_code.co_name

        # 스로틀링 처리
        now = QDateTime.currentDateTime()
        log_key = (filename, lineno, message)
        if log_key in cls._last_logs:
            last_time = cls._last_logs[log_key]
            if last_time.msecsTo(now) < cls._throttle_ms:
                return None

        cls._last_logs[log_key] = now
        if len(cls._last_logs) > 100:
            cls._last_logs.clear()

        # 타임스탬프
        timestamp = now.toString("HH:mm:ss.zzz")

        # 포맷팅
        level = re.search(r'\[([^\]]*)\]', message)
        if level is None:
            level = "INFO"
            message = f"[{level}] {message}"
        else:
            level = level.group(1)
        log_msg = f"[{timestamp}] [{filename}:{lineno} {funcname}()] {message}"
        print(log_msg)

        # UI 콜백 호출
        if cls._log_callback:
            try:
                # Keep source locations and verbose diagnostics on the console.
                display = message if ui_message is None else ui_message
                cls._log_callback(f"[{timestamp}] {display}", level)
            except Exception as e:
                print(f"로그 콜백 오류: {e}")

        return log_msg


# 편의 함수
def log(message, *, ui_message=None):
    """로그 출력 (어디서든 사용 가능)"""
    return Logger.log(message, skip_frames=2, ui_message=ui_message)
