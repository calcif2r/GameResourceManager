import sys
import os
import json
import time
import winreg
import ctypes
from ctypes import wintypes
import psutil
import comtypes
from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

import win32gui
import win32con
import win32process

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QBoxLayout,
    QPushButton, QLabel, QTableWidget, QTableWidgetItem, QHeaderView,
    QListWidget, QListWidgetItem, QLineEdit, QFrame, QSystemTrayIcon,
    QMenu, QMessageBox, QAbstractItemView, QInputDialog, QStackedLayout
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QSize, QAbstractNativeEventFilter
from PyQt6.QtGui import QColor, QIcon, QPixmap, QPainter, QAction, QFont, QFontMetrics

# .exe(PyInstaller) 및 .pyw 모두에서 실제 실행 파일 위치에 config.json 저장
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REG_NAME = "GameResourceManager"

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016


def get_resource_path(relative_path: str) -> str:
    """PyInstaller --onefile 내장 리소스 또는 로컬 폴더 리소스 경로 반환"""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(BASE_DIR, relative_path)


def is_windows_startup_enabled() -> bool:
    """Windows 시작프로그램 레지스트리 등록 여부 확인"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_REG_NAME)
            return True
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_windows_startup(enable: bool) -> tuple[bool, str]:
    """Windows 시작프로그램 레지스트리 등록/해제 (--minimized 플래그 포함)"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                if getattr(sys, 'frozen', False):
                    cmd = f'"{sys.executable}" --minimized'
                else:
                    pythonw = sys.executable.replace("python.exe", "pythonw.exe")
                    script = os.path.abspath(__file__)
                    cmd = f'"{pythonw}" "{script}" --minimized'
                winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, APP_REG_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as e:
        return False, str(e)


# Windows API 상수 및 구조체 정의
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_INFORMATION = 0x0200

ProcessPowerThrottling = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


psapi = ctypes.WinDLL('psapi.dll')
kernel32 = ctypes.WinDLL('kernel32.dll')

EmptyWorkingSet = psapi.EmptyWorkingSet
EmptyWorkingSet.argtypes = [wintypes.HANDLE]
EmptyWorkingSet.restype = wintypes.BOOL

SetProcessInformation = kernel32.SetProcessInformation
SetProcessInformation.argtypes = [wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD]
SetProcessInformation.restype = wintypes.BOOL

TOTAL_CORES = list(range(os.cpu_count() or 4))
RESTRICTED_CORES = TOTAL_CORES[-2:] if len(TOTAL_CORES) >= 4 else TOTAL_CORES[-1:]


def get_foreground_process_name() -> str:
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return ""
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid <= 0:
            return ""
        return psutil.Process(pid).name().lower()
    except Exception:
        return ""


def get_pids_by_exe_names(target_exes: set[str]) -> dict[str, set[int]]:
    """실행 파일명 집합에 해당하는 모든 PID 매핑 반환"""
    result = {exe: set() for exe in target_exes}
    if not target_exes:
        return result
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            pname = (proc.info['name'] or "").lower()
            if pname in result:
                result[pname].add(proc.info['pid'])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result


def find_top_windows_for_pids(target_pids: set[int], include_hidden: bool = False) -> list[int]:
    """실제 사용자 창(제목이 있고 일정 크기 이상인 최상위 창)만 탐색하여 보조 아이콘 증식 방지"""
    if not target_pids:
        return []
    found = []

    def enum_cb(hwnd, _):
        try:
            if win32gui.GetParent(hwnd) != 0:
                return True
            if not include_hidden and not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if (right - left) < 120 or (bottom - top) < 120:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid in target_pids:
                found.append(hwnd)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(enum_cb, None)
    except Exception:
        pass
    return found


def trim_process_memory(pid: int) -> bool:
    h_process = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, pid)
    if not h_process:
        return False
    try:
        return bool(EmptyWorkingSet(h_process))
    finally:
        kernel32.CloseHandle(h_process)


def set_process_eco_qos(pid: int, enable: bool) -> bool:
    h_process = kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
    if not h_process:
        return False
    try:
        state = PROCESS_POWER_THROTTLING_STATE()
        state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION
        state.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        state.StateMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED if enable else 0
        return bool(SetProcessInformation(
            h_process,
            ProcessPowerThrottling,
            ctypes.byref(state),
            ctypes.sizeof(state)
        ))
    finally:
        kernel32.CloseHandle(h_process)


class WindowsShutdownEventFilter(QAbstractNativeEventFilter):
    """Windows OS 종료/로그오프 시그널(WM_QUERYENDSESSION) 감지 시 즉시 원상복구"""
    def __init__(self, restore_callback):
        super().__init__()
        self.restore_callback = restore_callback

    def nativeEventFilter(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message in (WM_QUERYENDSESSION, WM_ENDSESSION):
                try:
                    self.restore_callback()
                except Exception:
                    pass
        return False, 0


class ResourceMonitorWorker(QThread):
    """백그라운드 리소스·오디오·RAM 모니터링 워커 스레드"""
    status_updated = pyqtSignal(dict)

    def __init__(self, initial_items: dict[str, dict]):
        super().__init__()
        self.items = {k.lower(): dict(v) for k, v in initial_items.items()}
        self.running = True
        self.paused = False
        self.trim_all_requested = False

        self.last_raw_fg = ""
        self.raw_fg_since = time.monotonic()
        self.confirmed_fg = ""
        self.game_states = {}

    def update_items(self, new_items: dict[str, dict]):
        new_map = {k.lower(): dict(v) for k, v in new_items.items()}
        removed = set(self.items.keys()) - set(new_map.keys())
        newly_bypassed = {
            exe for exe, cfg in new_map.items()
            if cfg.get("bypass", False) and not self.items.get(exe, {}).get("bypass", False)
        }
        self.items = new_map

        if removed:
            self._restore_specific_processes(removed, restore_audio=True)
        if newly_bypassed:
            self._restore_specific_processes(newly_bypassed, restore_audio=False)

        for exe in (removed | newly_bypassed):
            if exe in self.game_states:
                self.game_states[exe]["inactive_since"] = None
                self.game_states[exe]["ram_trimmed"] = False
                self.game_states[exe]["eco_active"] = False

    def set_paused(self, paused: bool):
        self.paused = paused
        if self.paused:
            self._restore_specific_processes(set(self.items.keys()), restore_audio=True)
            for exe in self.game_states:
                self.game_states[exe]["inactive_since"] = None
                self.game_states[exe]["ram_trimmed"] = False
                self.game_states[exe]["eco_active"] = False

    def request_trim_all_now(self):
        self.trim_all_requested = True

    def stop(self):
        self.running = False
        self.wait(2000)

    def _set_process_audio_mute(self, target_exes: set[str], mute: bool):
        if not target_exes:
            return
        try:
            sessions = AudioUtilities.GetAllSessions()
            for session in sessions:
                if session.Process:
                    pname = session.Process.name().lower()
                    if pname in target_exes:
                        volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                        if volume.GetMute() != int(mute):
                            volume.SetMute(int(mute), None)
        except Exception:
            pass

    def _restore_specific_processes(self, target_exes: set[str], restore_audio: bool = True):
        if not target_exes:
            return
        try:
            comtypes.CoInitialize()
            if restore_audio:
                self._set_process_audio_mute(target_exes, mute=False)
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    pname = (proc.info['name'] or "").lower()
                    if pname in target_exes:
                        if proc.nice() != psutil.NORMAL_PRIORITY_CLASS:
                            proc.nice(psutil.NORMAL_PRIORITY_CLASS)
                        if proc.cpu_affinity() != TOTAL_CORES:
                            proc.cpu_affinity(TOTAL_CORES)
                        set_process_eco_qos(proc.pid, enable=False)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        finally:
            comtypes.CoUninitialize()

    def run(self):
        comtypes.CoInitialize()
        try:
            while self.running:
                now = time.monotonic()
                raw_fg = get_foreground_process_name()

                if raw_fg != self.last_raw_fg:
                    self.last_raw_fg = raw_fg
                    self.raw_fg_since = now
                elif (now - self.raw_fg_since) >= 1.0:
                    self.confirmed_fg = raw_fg

                current_items = dict(self.items)
                whitelist_keys = set(current_items.keys())

                running_targets = {}
                for proc in psutil.process_iter(['pid', 'name', 'memory_info']):
                    try:
                        pname = (proc.info['name'] or "").lower()
                        if pname in whitelist_keys:
                            running_targets.setdefault(pname, []).append(proc)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

                audio_mute_map = {}
                try:
                    sessions = AudioUtilities.GetAllSessions()
                    for session in sessions:
                        if session.Process:
                            pname = session.Process.name().lower()
                            if pname in whitelist_keys:
                                vol = session._ctl.QueryInterface(ISimpleAudioVolume)
                                audio_mute_map[pname] = bool(vol.GetMute())
                except Exception:
                    pass

                do_trim_all = self.trim_all_requested
                if do_trim_all:
                    self.trim_all_requested = False

                ui_report = {}

                for exe in sorted(whitelist_keys):
                    cfg = current_items[exe]
                    memo = cfg.get("memo", "")
                    is_bypass = cfg.get("bypass", False)
                    audio_mode = cfg.get("audio_mode", "auto")

                    procs = running_targets.get(exe, [])
                    if not procs:
                        self.game_states[exe] = {"inactive_since": None, "ram_trimmed": False, "eco_active": False}
                        ui_report[exe] = {
                            "state_type": "offline",
                            "status": "미실행",
                            "memo": memo,
                            "bypass": is_bypass,
                            "audio_mode": audio_mode,
                            "is_muted": False,
                            "cpu": "-",
                            "ram_mb": 0
                        }
                        continue

                    total_rss = 0
                    for p in procs:
                        try:
                            total_rss += p.memory_info().rss
                        except Exception:
                            pass
                    ram_mb = round(total_rss / (1024 * 1024))

                    state = self.game_states.setdefault(exe, {
                        "inactive_since": None,
                        "ram_trimmed": False,
                        "eco_active": False
                    })

                    # 1) 전체 일시정지 상태
                    if self.paused:
                        ui_report[exe] = {
                            "state_type": "paused",
                            "status": "일시정지",
                            "memo": memo,
                            "bypass": is_bypass,
                            "audio_mode": audio_mode,
                            "is_muted": audio_mute_map.get(exe, False),
                            "cpu": f"정상 · {len(TOTAL_CORES)}코어",
                            "ram_mb": ram_mb
                        }
                        continue

                    is_active = (exe == self.confirmed_fg)

                    # 오디오 목표 상태 결정 (절전 제외 여부와 무관하게 독립 동작)
                    if audio_mode == "mute":
                        desired_mute = True
                    elif audio_mode == "unmute":
                        desired_mute = False
                    else:
                        desired_mute = not is_active

                    if audio_mute_map.get(exe) != desired_mute:
                        self._set_process_audio_mute({exe}, mute=desired_mute)

                    # 2) 개별 절전 제외 (CPU·RAM 절전 제어만 해제하고 오디오는 위 설정대로 제어)
                    if is_bypass:
                        state["inactive_since"] = None
                        state["ram_trimmed"] = False
                        for p in procs:
                            try:
                                if p.nice() != psutil.NORMAL_PRIORITY_CLASS:
                                    p.nice(psutil.NORMAL_PRIORITY_CLASS)
                                if p.cpu_affinity() != TOTAL_CORES:
                                    p.cpu_affinity(TOTAL_CORES)
                                if state.get("eco_active", True):
                                    set_process_eco_qos(p.pid, enable=False)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        state["eco_active"] = False

                        ui_report[exe] = {
                            "state_type": "bypass",
                            "status": "제외",
                            "memo": memo,
                            "bypass": True,
                            "audio_mode": audio_mode,
                            "is_muted": desired_mute,
                            "cpu": f"보통 · {len(TOTAL_CORES)}코어",
                            "ram_mb": ram_mb
                        }
                        continue

                    # 3) 활성(포그라운드) 상태
                    if is_active:
                        state["inactive_since"] = None
                        state["ram_trimmed"] = False

                        for p in procs:
                            try:
                                if p.nice() != psutil.NORMAL_PRIORITY_CLASS:
                                    p.nice(psutil.NORMAL_PRIORITY_CLASS)
                                if p.cpu_affinity() != TOTAL_CORES:
                                    p.cpu_affinity(TOTAL_CORES)
                                if state.get("eco_active", True):
                                    set_process_eco_qos(p.pid, enable=False)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        state["eco_active"] = False

                        ui_report[exe] = {
                            "state_type": "active",
                            "status": "활성",
                            "memo": memo,
                            "bypass": False,
                            "audio_mode": audio_mode,
                            "is_muted": desired_mute,
                            "cpu": f"보통 · {len(TOTAL_CORES)}코어",
                            "ram_mb": ram_mb
                        }

                    # 4) 비활성(백그라운드) 절전 상태
                    else:
                        if state["inactive_since"] is None:
                            state["inactive_since"] = now

                        eco_ok = False
                        affinity_applied = False
                        for p in procs:
                            try:
                                if p.nice() != psutil.BELOW_NORMAL_PRIORITY_CLASS:
                                    p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                                if p.cpu_affinity() != RESTRICTED_CORES:
                                    p.cpu_affinity(RESTRICTED_CORES)
                                affinity_applied = True
                                if set_process_eco_qos(p.pid, enable=True):
                                    eco_ok = True
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        state["eco_active"] = eco_ok

                        inactive_duration = now - state["inactive_since"]
                        should_trim = do_trim_all or (inactive_duration >= 30.0 and not state["ram_trimmed"])
                        if should_trim:
                            trimmed_any = False
                            for p in procs:
                                if trim_process_memory(p.pid):
                                    trimmed_any = True
                            if trimmed_any:
                                state["ram_trimmed"] = True

                        if state["ram_trimmed"]:
                            state_type = "trimmed"
                            status_str = "절전"
                        else:
                            state_type = "background"
                            remain = max(0, int(30 - inactive_duration))
                            status_str = f"{remain}s"

                        core_info = f"{len(RESTRICTED_CORES)}코어" if affinity_applied else "제한됨"
                        eco_info = "+EcoQoS" if eco_ok else ""
                        ui_report[exe] = {
                            "state_type": state_type,
                            "status": status_str,
                            "memo": memo,
                            "bypass": False,
                            "audio_mode": audio_mode,
                            "is_muted": desired_mute,
                            "cpu": f"낮음 · {core_info}{eco_info}",
                            "ram_mb": ram_mb
                        }

                self.status_updated.emit(ui_report)
                time.sleep(0.25)

        finally:
            self._restore_specific_processes(set(self.items.keys()), restore_audio=True)
            comtypes.CoUninitialize()


class ElidedLabel(QLabel):
    """폭이 좁아지면 자동으로 말줄임(...) 처리하고 전체 텍스트를 툴팁으로 보여주는 라벨"""
    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full_text = text

    def setText(self, text: str):
        if self._full_text != text:
            self._full_text = text
        self._update_elided()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self):
        fm = QFontMetrics(self.font())
        avail = max(24, self.width() - 8)
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        super().setText(elided)


class ProcessMemoCell(QWidget):
    """프로세스명 + 메모 우선 표시 + [✏️] 편집 버튼 통합 셀 (인플레이스 업데이트 지원)"""
    def __init__(self, exe_name: str, on_edit_callback):
        super().__init__()
        self.exe_name = exe_name
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 6, 3)
        layout.setSpacing(8)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(1)

        self.lbl_main = ElidedLabel(exe_name)
        self.lbl_main.setFont(QFont("Malgun Gothic", 9, QFont.Weight.Bold))

        self.lbl_sub = ElidedLabel("")
        self.lbl_sub.setFont(QFont("Malgun Gothic", 8))
        self.lbl_sub.setStyleSheet("background: transparent; color: #6B7280;")
        self.lbl_sub.hide()

        text_box.addWidget(self.lbl_main)
        text_box.addWidget(self.lbl_sub)

        btn_edit = QPushButton("✏️")
        btn_edit.setObjectName("InlineIconBtn")
        btn_edit.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_edit.setFixedSize(26, 26)
        btn_edit.setToolTip("메모 편집")
        btn_edit.clicked.connect(lambda _, e=exe_name: on_edit_callback(e))

        layout.addLayout(text_box, stretch=1)
        layout.addWidget(btn_edit)

    def update_content(self, memo: str, is_offline: bool):
        if memo:
            self.lbl_main.setText(memo)
            self.lbl_main.setStyleSheet(
                f"background: transparent; color: {'#F3F4F6' if not is_offline else '#9CA3AF'};"
            )
            self.lbl_sub.setText(self.exe_name)
            self.lbl_sub.show()
            self.setToolTip(f"{memo} ({self.exe_name})")
        else:
            self.lbl_main.setText(self.exe_name)
            self.lbl_main.setStyleSheet(
                f"background: transparent; color: {'#F3F4F6' if not is_offline else '#6B7280'};"
            )
            self.lbl_sub.hide()
            self.setToolTip(f"{self.exe_name}\n우측 ✏️ 버튼을 눌러 메모를 추가할 수 있습니다.")


class StatusBadgeWidget(QWidget):
    """완벽한 정원 도트와 초간결 텍스트를 보여주는 필(Pill) 상태 뱃지 (인플레이스 업데이트 지원)"""
    STYLES = {
        "active": ("#064E3B", "#34D399", "#059669"),
        "bypass": ("#134E4A", "#2DD4BF", "#0D9488"),
        "background": ("#451A03", "#FBBF24", "#D97706"),
        "trimmed": ("#1E3A8A", "#60A5FA", "#2563EB"),
        "paused": ("#2E1065", "#C084FC", "#7C3AED"),
        "offline": ("#1F2937", "#9CA3AF", "#374151"),
    }

    def __init__(self):
        super().__init__()
        self._last_state = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        outer_layout = QHBoxLayout(self)
        outer_layout.setContentsMargins(6, 4, 6, 4)
        outer_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.pill = QFrame()
        pill_layout = QHBoxLayout(self.pill)
        pill_layout.setContentsMargins(8, 2, 9, 2)
        pill_layout.setSpacing(5)

        self.dot = QFrame()
        self.dot.setFixedSize(7, 7)

        self.lbl = QLabel("")
        self.lbl.setFont(QFont("Malgun Gothic", 9, QFont.Weight.Bold))

        pill_layout.addWidget(self.dot)
        pill_layout.addWidget(self.lbl)
        outer_layout.addWidget(self.pill)

    def update_status(self, text: str, state_type: str):
        if self.lbl.text() != text:
            self.lbl.setText(text)
        if self._last_state != state_type:
            self._last_state = state_type
            bg, fg, border = self.STYLES.get(state_type, self.STYLES["offline"])
            self.pill.setStyleSheet(f"""
                QFrame {{
                    background-color: {bg};
                    border: 1px solid {border};
                    border-radius: 10px;
                }}
            """)
            self.dot.setStyleSheet(f"""
                QFrame {{
                    background-color: {fg};
                    border: none;
                    border-radius: 3px;
                }}
            """)
            self.lbl.setStyleSheet(f"background: transparent; border: none; color: {fg};")


class BypassToggleCell(QWidget):
    """절전 제외(일반 ↔ 제외됨) 인플레이스 토글 셀"""
    def __init__(self, exe: str, on_toggle_callback):
        super().__init__()
        self._last_bypass = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.btn = QPushButton("일반")
        self.btn.setObjectName("CellToggleBtn")
        self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn.setFixedSize(56, 25)
        self.btn.setToolTip("클릭하여 절전 제외 전환 (CPU·RAM 절전 제어만 해제되며 오디오는 별도 제어 가능)")
        self.btn.clicked.connect(lambda _, e=exe: on_toggle_callback(e))
        layout.addWidget(self.btn)

    def update_bypass(self, is_bypass: bool):
        if self._last_bypass == is_bypass:
            return
        self._last_bypass = is_bypass
        if is_bypass:
            self.btn.setText("제외됨")
            self.btn.setStyleSheet("""
                QPushButton#CellToggleBtn {
                    background-color: #134E4A;
                    color: #2DD4BF;
                    border: 1px solid #0D9488;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 3px;
                }
                QPushButton#CellToggleBtn:hover {
                    background-color: #0F766E;
                    color: #FFFFFF;
                }
            """)
        else:
            self.btn.setText("일반")
            self.btn.setStyleSheet("""
                QPushButton#CellToggleBtn {
                    background-color: #222226;
                    color: #9CA3AF;
                    border: 1px solid #333338;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 3px;
                }
                QPushButton#CellToggleBtn:hover {
                    background-color: #2E2E34;
                    color: #E5E7EB;
                }
            """)


class AudioToggleCell(QWidget):
    """오디오 상태 및 3단 모드(자동/끔/켬) 인플레이스 토글 셀 (62x25 컴팩트 크기)"""
    def __init__(self, exe: str, on_cycle_callback):
        super().__init__()
        self._last_key = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.btn = QPushButton("-")
        self.btn.setObjectName("CellAudioBtn")
        self.btn.setFixedSize(62, 25)
        self.btn.clicked.connect(lambda _, e=exe: on_cycle_callback(e))
        layout.addWidget(self.btn)

    def update_audio(self, state_type: str, audio_mode: str, is_muted: bool):
        key = (state_type == "offline", audio_mode, is_muted)
        if self._last_key == key:
            return
        self._last_key = key

        if state_type == "offline":
            self.btn.setText("-")
            self.btn.setEnabled(False)
            self.btn.setCursor(Qt.CursorShape.ArrowCursor)
            self.btn.setToolTip("")
            self.btn.setStyleSheet("""
                QPushButton#CellAudioBtn {
                    background: transparent;
                    border: none;
                    color: #6B7280;
                    font-size: 12px;
                    padding: 0px;
                }
            """)
            return

        self.btn.setEnabled(True)
        self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn.setToolTip("클릭하여 오디오 모드 전환 (자동 → 항상 끔 → 항상 켬)")

        if audio_mode == "mute":
            self.btn.setText("🔇 끔")
            self.btn.setStyleSheet("""
                QPushButton#CellAudioBtn {
                    background-color: #3F1D1D;
                    color: #FCA5A5;
                    border: 1px solid #991B1B;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 2px;
                }
                QPushButton#CellAudioBtn:hover { background-color: #7F1D1D; }
            """)
        elif audio_mode == "unmute":
            self.btn.setText("📢 켬")
            self.btn.setStyleSheet("""
                QPushButton#CellAudioBtn {
                    background-color: #064E3B;
                    color: #6EE7B7;
                    border: 1px solid #059669;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 2px;
                }
                QPushButton#CellAudioBtn:hover { background-color: #047857; }
            """)
        else:
            self.btn.setText("🔇 자동" if is_muted else "🔊 자동")
            if is_muted:
                self.btn.setStyleSheet("""
                    QPushButton#CellAudioBtn {
                        background-color: #222226;
                        color: #9CA3AF;
                        border: 1px solid #333338;
                        border-radius: 5px;
                        font-size: 11px;
                        font-weight: bold;
                        padding: 0px 2px;
                    }
                    QPushButton#CellAudioBtn:hover { background-color: #2E2E34; color: #E5E7EB; }
                """)
            else:
                self.btn.setStyleSheet("""
                    QPushButton#CellAudioBtn {
                        background-color: #1E293B;
                        color: #34D399;
                        border: 1px solid #334155;
                        border-radius: 5px;
                        font-size: 11px;
                        font-weight: bold;
                        padding: 0px 2px;
                    }
                    QPushButton#CellAudioBtn:hover { background-color: #334155; }
                """)


class ProcessRowWidget(QWidget):
    """하단/우측 실행 중인 프로세스 리스트 행 위젯"""
    def __init__(self, exe_name: str, is_registered: bool, memo: str, on_toggle_callback):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.exe_name = exe_name
        self.is_registered = is_registered
        self.on_toggle_callback = on_toggle_callback

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 8, 5)
        layout.setSpacing(8)

        display_text = f"{memo} ({exe_name})" if (is_registered and memo) else exe_name
        lbl_name = ElidedLabel(display_text)
        lbl_name.setToolTip(display_text)
        lbl_name.setStyleSheet(
            f"background: transparent; color: {'#60A5FA' if is_registered else '#E5E7EB'}; "
            f"font-weight: {'bold' if is_registered else 'normal'}; font-size: 13px;"
        )

        btn = QPushButton("✓ 등록됨" if is_registered else "+ 추가")
        btn.setObjectName("ProcRowBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(72, 26)
        if is_registered:
            btn.setStyleSheet("""
                QPushButton#ProcRowBtn {
                    background-color: #1E3A8A;
                    color: #93C5FD;
                    border: 1px solid #2563EB;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 4px;
                }
                QPushButton#ProcRowBtn:hover {
                    background-color: #7F1D1D;
                    color: #FCA5A5;
                    border: 1px solid #DC2626;
                }
            """)
        else:
            btn.setStyleSheet("""
                QPushButton#ProcRowBtn {
                    background-color: #27272A;
                    color: #E4E4E7;
                    border: 1px solid #3F3F46;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                    padding: 0px 4px;
                }
                QPushButton#ProcRowBtn:hover {
                    background-color: #3B82F6;
                    color: #FFFFFF;
                    border: 1px solid #3B82F6;
                }
            """)

        btn.clicked.connect(lambda: self.on_toggle_callback(self.exe_name))

        layout.addWidget(lbl_name, stretch=1)
        layout.addWidget(btn)


class StatCard(QFrame):
    """상단 실시간 상태 요약 미니 카드"""
    def __init__(self, title: str, accent_color: str):
        super().__init__()
        self.setObjectName("StatCard")
        self.accent_color = accent_color

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)

        self.lbl_title = QLabel(title)
        self.lbl_title.setStyleSheet("background: transparent; color: #9CA3AF; font-size: 11px; font-weight: bold;")

        self.lbl_value = QLabel("0 개")
        self.lbl_value.setStyleSheet(f"background: transparent; color: {accent_color}; font-size: 18px; font-weight: bold;")

        layout.addWidget(self.lbl_title)
        layout.addWidget(self.lbl_value)

    def set_value(self, val: str):
        if self.lbl_value.text() != val:
            self.lbl_value.setText(val)


class GameResourceManagerApp(QMainWindow):
    """컬럼별 오름/내림차순 정렬·정렬초기화·카운트다운 정렬 잠금·미실행 하단 분리를 적용한 게임 리소스 매니저"""

    BASE_HEADERS = ["프로세스 / 메모", "상태", "절전 제외", "오디오", "CPU / 코어", "RAM"]

    def __init__(self):
        super().__init__()
        self.setWindowTitle("GameResourceManager")
        self.resize(800, 900)
        self.setMinimumSize(720, 440)

        self.app_icon = self.load_app_icon()
        self.setWindowIcon(self.app_icon)

        self.items, crashed_hidden = self.load_config()
        self.hidden_windows: dict[str, list[int]] = {}
        self.row_exe_list: list[str] = []
        self.latest_report: dict = {}

        # 기본 정렬: 0번 컬럼(프로세스 / 메모) 오름차순
        self.sort_col: int = 0
        self.sort_asc: bool = True
        self.has_countdown: bool = False

        self.is_paused = False
        self.force_quit = False
        self.all_running_exes = []
        self._is_compact_mode = False

        self.init_ui()
        self.init_tray()
        self.apply_dark_theme()
        self._update_header_sort_indicators()

        if crashed_hidden:
            self.recover_crashed_hidden_windows(crashed_hidden)

        self.worker = ResourceMonitorWorker(self.items)
        self.worker.status_updated.connect(self.update_status_table)
        self.worker.start()

        self.refresh_running_processes()
        self.apply_aspect_preset("portrait")

    def load_app_icon(self) -> QIcon:
        ico_path = get_resource_path("app_icon.ico")
        if os.path.exists(ico_path):
            return QIcon(ico_path)

        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#3B82F6"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(4, 4, 56, 56, 16, 16)
        painter.setPen(QColor("#FFFFFF"))
        painter.setFont(QFont("Segoe UI", 28, QFont.Weight.Bold))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "G")
        painter.end()
        return QIcon(pixmap)

    def load_config(self) -> tuple[dict[str, dict], set[str]]:
        crashed_hidden = set()
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data.get("hidden_exes"), list):
                        crashed_hidden = {x.strip().lower() for x in data["hidden_exes"] if x.strip()}
                    if isinstance(data.get("items"), dict):
                        loaded = {}
                        for k, v in data["items"].items():
                            exe = k.strip().lower()
                            loaded[exe] = {
                                "memo": str(v.get("memo", "")),
                                "bypass": bool(v.get("bypass", False)),
                                "audio_mode": v.get("audio_mode", "auto")
                                if v.get("audio_mode") in ("auto", "mute", "unmute") else "auto"
                            }
                        return loaded, crashed_hidden
                    if isinstance(data.get("whitelist"), list):
                        return {
                            name.strip().lower(): {"memo": "", "bypass": False, "audio_mode": "auto"}
                            for name in data["whitelist"] if name.strip()
                        }, crashed_hidden
            except Exception:
                return {}, crashed_hidden
        return {}, crashed_hidden

    def save_config(self):
        try:
            payload = {
                "items": self.items,
                "hidden_exes": sorted(self.hidden_windows.keys())
            }
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except Exception as e:
            QMessageBox.warning(self, "저장 오류", f"설정 저장에 실패했습니다:\n{e}")

    def recover_crashed_hidden_windows(self, crashed_exes: set[str]):
        """비정상 종료/방전 후 재실행 시 숨겨진 채 남아있던 게임 창을 즉시 복구"""
        pid_map = get_pids_by_exe_names(crashed_exes)
        recovered_count = 0
        for exe, pids in pid_map.items():
            hwnds = find_top_windows_for_pids(pids, include_hidden=True)
            for hwnd in hwnds:
                try:
                    if not win32gui.IsWindowVisible(hwnd):
                        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                        recovered_count += 1
                except Exception:
                    pass
        self.hidden_windows.clear()
        self.save_config()
        if recovered_count > 0:
            self.tray_icon.showMessage(
                "비정상 종료 복구 완료",
                f"이전 실행 중 숨겨져 있던 게임 창 {recovered_count}개를 안전하게 복원했습니다.",
                QSystemTrayIcon.MessageIcon.Information,
                3000
            )

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(12)

        # 1. 상단 헤더 카드
        header_card = QFrame()
        header_card.setObjectName("CardFrame")
        header_main = QVBoxLayout(header_card)
        header_main.setContentsMargins(16, 12, 16, 12)
        header_main.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("게임 백그라운드 리소스 & 오디오 자동 제어기")
        title_lbl.setObjectName("HeaderTitle")
        self.sub_lbl = QLabel("1초 디바운스 · 자동 음소거 · 코어 격리 & EcoQoS · 30초 절전 · 창 숨기기")
        self.sub_lbl.setObjectName("SubTitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.sub_lbl)

        # [👁️ 게임 숨기기] 드롭다운 버튼
        self.btn_hide_games = QPushButton("👁️  게임 숨기기")
        self.btn_hide_games.setObjectName("HideGamesBtn")
        self.btn_hide_games.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_hide_games.setFixedHeight(36)
        self.btn_hide_games.setFixedWidth(142)

        self.hide_menu = QMenu(self)
        self.hide_menu.setStyleSheet("""
            QMenu {
                background-color: #1E1E22;
                color: #F3F4F6;
                border: 1px solid #3F3F46;
                border-radius: 8px;
                padding: 6px;
            }
            QMenu::item {
                padding: 8px 18px;
                border-radius: 5px;
                font-size: 13px;
            }
            QMenu::item:selected {
                background-color: #3B82F6;
                color: #FFFFFF;
            }
            QMenu::item:disabled {
                color: #6B7280;
            }
            QMenu::separator {
                height: 1px;
                background: #2E2E32;
                margin: 5px 8px;
            }
        """)
        self.hide_menu.aboutToShow.connect(self.populate_hide_menu)
        self.btn_hide_games.setMenu(self.hide_menu)

        # [⚙️ 설정] 드롭다운 버튼
        self.btn_settings = QPushButton("⚙️  설정")
        self.btn_settings.setObjectName("SettingsBtnActive")
        self.btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_settings.setFixedHeight(36)
        self.btn_settings.setFixedWidth(104)

        self.settings_menu = QMenu(self)
        self.settings_menu.setStyleSheet("""
            QMenu {
                background-color: #1E1E22;
                color: #F3F4F6;
                border: 1px solid #3F3F46;
                border-radius: 8px;
                padding: 6px;
            }
            QMenu::item {
                padding: 8px 18px;
                border-radius: 5px;
                font-size: 13px;
            }
            QMenu::item:selected {
                background-color: #3B82F6;
                color: #FFFFFF;
            }
            QMenu::separator {
                height: 1px;
                background: #2E2E32;
                margin: 5px 8px;
            }
        """)

        self.act_pause = QAction("⏸  전체 일시정지", self)
        self.act_pause.triggered.connect(self.toggle_pause)

        self.act_trim_now = QAction("🧹  백그라운드 게임 RAM 즉시 정리", self)
        self.act_trim_now.triggered.connect(self.trigger_trim_all_now)

        self.act_clear_bypass = QAction("🔄  모든 절전 제외 일괄 해제", self)
        self.act_clear_bypass.triggered.connect(self.clear_all_bypass)

        self.act_startup = QAction("Windows 시작 시 자동 실행 (트레이 시작)", self)
        self.act_startup.setCheckable(True)
        self.act_startup.setChecked(is_windows_startup_enabled())
        self.act_startup.triggered.connect(self.toggle_windows_startup)

        self.act_quit = QAction("🛑  안전 복구 후 완전 종료", self)
        self.act_quit.triggered.connect(self.safe_quit)

        self.settings_menu.addAction(self.act_pause)
        self.settings_menu.addSeparator()
        self.settings_menu.addAction(self.act_trim_now)
        self.settings_menu.addAction(self.act_clear_bypass)
        self.settings_menu.addSeparator()
        self.settings_menu.addAction(self.act_startup)
        self.settings_menu.addSeparator()
        self.settings_menu.addAction(self.act_quit)

        self.btn_settings.setMenu(self.settings_menu)

        top_row.addLayout(title_box, stretch=1)
        top_row.addWidget(self.btn_hide_games)
        top_row.addWidget(self.btn_settings)
        header_main.addLayout(top_row)

        # 화면 비율 프리셋 바
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        lbl_preset = QLabel("화면 비율:")
        lbl_preset.setStyleSheet("color: #9CA3AF; font-size: 11px; font-weight: bold;")
        preset_row.addWidget(lbl_preset)

        self.preset_btns = {}
        presets = [
            ("portrait", "📱 3:4 세로형"),
            ("wide", "🖥️ 16:10 와이드"),
            ("mini", "📌 미니 모드"),
        ]
        for key, label in presets:
            btn = QPushButton(label)
            btn.setObjectName("PresetBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(25)
            btn.clicked.connect(lambda _, k=key: self.apply_aspect_preset(k))
            preset_row.addWidget(btn)
            self.preset_btns[key] = btn

        preset_row.addStretch()
        header_main.addLayout(preset_row)
        root_layout.addWidget(header_card)

        # 2. 실시간 요약 대시보드 카드 4종
        stats_layout = QHBoxLayout()
        stats_layout.setSpacing(10)

        self.card_total = StatCard("등록된 게임", "#F3F4F6")
        self.card_active = StatCard("활성 / 제외", "#34D399")
        self.card_bg = StatCard("대기 카운트", "#FBBF24")
        self.card_trimmed = StatCard("절전 완료", "#60A5FA")

        stats_layout.addWidget(self.card_total)
        stats_layout.addWidget(self.card_active)
        stats_layout.addWidget(self.card_bg)
        stats_layout.addWidget(self.card_trimmed)
        root_layout.addLayout(stats_layout)

        # 3. 반응형 메인 컨텐츠 영역
        self.body_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.body_layout.setSpacing(12)

        # [패널 1] 등록된 게임 실시간 모니터링 (실행 중만 노출 + 하단 미실행 바)
        self.left_card = QFrame()
        self.left_card.setObjectName("CardFrame")
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(14, 14, 14, 14)
        left_layout.setSpacing(10)

        left_header = QHBoxLayout()
        left_header.setSpacing(8)
        lbl_table = QLabel("등록된 게임 실시간 상태")
        lbl_table.setObjectName("SectionTitle")

        self.lbl_sort_lock = QLabel("🔒 카운트다운 중 정렬 잠금")
        self.lbl_sort_lock.setStyleSheet("""
            background-color: #2E1F08;
            color: #FBBF24;
            border: 1px solid #92400E;
            border-radius: 6px;
            font-size: 11px;
            font-weight: bold;
            padding: 3px 8px;
        """)
        self.lbl_sort_lock.hide()

        self.btn_reset_sort = QPushButton("정렬 초기화")
        self.btn_reset_sort.setObjectName("InlineIconBtn")
        self.btn_reset_sort.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_sort.setFixedSize(76, 28)
        self.btn_reset_sort.setToolTip("기본 정렬(프로세스 / 메모 이름순)로 되돌립니다.")
        self.btn_reset_sort.clicked.connect(self.reset_sort_to_default)
        self.btn_reset_sort.hide()

        self.btn_remove = QPushButton("선택 제거")
        self.btn_remove.setObjectName("DangerBtn")
        self.btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove.setFixedHeight(28)
        self.btn_remove.clicked.connect(self.remove_selected_whitelist)

        left_header.addWidget(lbl_table)
        left_header.addWidget(self.lbl_sort_lock)
        left_header.addStretch()
        left_header.addWidget(self.btn_reset_sort)
        left_header.addWidget(self.btn_remove)
        left_layout.addLayout(left_header)

        table_container = QWidget()
        self.table_stack = QStackedLayout(table_container)
        self.table_stack.setContentsMargins(0, 0, 0, 0)

        # 6열 슬림 구성: 프로세스 / 메모 | 상태 | 절전 제외 | 오디오 | CPU / 코어 | RAM
        self.status_table = QTableWidget(0, 6)
        self.status_table.setHorizontalHeaderLabels(self.BASE_HEADERS)
        self.status_table.verticalHeader().setVisible(False)
        self.status_table.verticalHeader().setDefaultSectionSize(46)
        self.status_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.status_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.status_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.status_table.setShowGrid(False)
        self.status_table.setAlternatingRowColors(True)
        self.status_table.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.status_table.cellDoubleClicked.connect(self.on_table_double_clicked)

        header = self.status_table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.sectionClicked.connect(self.on_header_clicked)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)

        # 오디오 박스(62x25) 축소에 맞춘 컬럼 폭 설정
        self.status_table.setColumnWidth(1, 100)
        self.status_table.setColumnWidth(2, 92)
        self.status_table.setColumnWidth(3, 94)

        empty_widget = QFrame()
        empty_widget.setStyleSheet("""
            QFrame {
                background-color: #141416;
                border: 1px dashed #2E2E32;
                border-radius: 8px;
            }
        """)
        empty_layout = QVBoxLayout(empty_widget)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty_title = QLabel("실행 중인 등록 게임이 없습니다")
        self.lbl_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty_title.setStyleSheet("border: none; color: #9CA3AF; font-size: 14px; font-weight: bold;")
        self.lbl_empty_sub = QLabel("게임을 실행하면 자동으로 모니터링이 시작됩니다.")
        self.lbl_empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty_sub.setStyleSheet("border: none; color: #6B7280; font-size: 12px; margin-top: 4px;")
        empty_layout.addWidget(self.lbl_empty_title)
        empty_layout.addWidget(self.lbl_empty_sub)

        self.table_stack.addWidget(self.status_table)
        self.table_stack.addWidget(empty_widget)
        left_layout.addWidget(table_container)

        # 하단 미실행 등록 게임 분리 바 (항상 맨 아래에 배치되어 정렬/필터 간섭 차단)
        self.offline_bar = QFrame()
        self.offline_bar.setStyleSheet("""
            QFrame {
                background-color: #161619;
                border: 1px solid #26262A;
                border-radius: 8px;
            }
        """)
        offline_layout = QHBoxLayout(self.offline_bar)
        offline_layout.setContentsMargins(10, 6, 10, 6)
        offline_layout.setSpacing(8)

        self.lbl_offline_summary = ElidedLabel("미실행 (0):")
        self.lbl_offline_summary.setStyleSheet("border: none; color: #9CA3AF; font-size: 12px;")

        self.btn_manage_offline = QPushButton("미실행 관리 ▾")
        self.btn_manage_offline.setObjectName("InlineIconBtn")
        self.btn_manage_offline.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_manage_offline.setFixedSize(92, 24)
        self.btn_manage_offline.clicked.connect(self.open_offline_manage_menu)

        offline_layout.addWidget(self.lbl_offline_summary, stretch=1)
        offline_layout.addWidget(self.btn_manage_offline)
        self.offline_bar.hide()
        left_layout.addWidget(self.offline_bar)

        self.body_layout.addWidget(self.left_card, stretch=1)

        # [패널 2] 실행 중인 프로세스 빠른 추가
        self.right_card = QFrame()
        self.right_card.setObjectName("CardFrame")
        right_layout = QVBoxLayout(self.right_card)
        right_layout.setContentsMargins(14, 14, 14, 14)
        right_layout.setSpacing(10)

        right_header = QHBoxLayout()
        lbl_proc = QLabel("실행 중인 프로세스")
        lbl_proc.setObjectName("SectionTitle")

        self.btn_refresh = QPushButton("↻ 새로고침")
        self.btn_refresh.setObjectName("SecondaryBtn")
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.setFixedHeight(28)
        self.btn_refresh.clicked.connect(self.refresh_running_processes)

        right_header.addWidget(lbl_proc)
        right_header.addStretch()
        right_header.addWidget(self.btn_refresh)
        right_layout.addLayout(right_header)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("🔍  프로세스 검색 (예: lostark, wuthering, df...)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.filter_process_list)
        right_layout.addWidget(self.search_input)

        self.proc_list = QListWidget()
        self.proc_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.proc_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        right_layout.addWidget(self.proc_list)

        self.body_layout.addWidget(self.right_card, stretch=1)
        root_layout.addLayout(self.body_layout)

    def _update_header_sort_indicators(self):
        is_default = (self.sort_col == 0 and self.sort_asc)
        if hasattr(self, "btn_reset_sort"):
            self.btn_reset_sort.setVisible(not is_default)

        if is_default:
            self.status_table.setHorizontalHeaderLabels(self.BASE_HEADERS)
            return

        arrow = " ▲" if self.sort_asc else " ▼"
        labels = [
            f"{base}{arrow}" if idx == self.sort_col else base
            for idx, base in enumerate(self.BASE_HEADERS)
        ]
        self.status_table.setHorizontalHeaderLabels(labels)

    def reset_sort_to_default(self):
        """기본 정렬(프로세스 / 메모 이름순)로 즉시 복귀"""
        if self.has_countdown:
            self.tray_icon.showMessage(
                "정렬 일시 잠금",
                "백그라운드 카운트다운 진행 중에는 오류 방지를 위해 정렬이 잠깁니다.",
                QSystemTrayIcon.MessageIcon.Information,
                1500
            )
            return
        self.sort_col = 0
        self.sort_asc = True
        self._update_header_sort_indicators()
        if self.row_exe_list and self.latest_report:
            sorted_exes = self._apply_current_sort(self.row_exe_list, self.latest_report)
            self._rebuild_table_rows(sorted_exes)
            self._refresh_cells_in_place(self.latest_report)

    def _get_sort_key(self, exe: str, info: dict):
        """컬럼별 세밀 정렬 키 생성 (실행 중 게임 대상)"""
        col = self.sort_col
        memo = (info.get("memo") or "").strip().lower()
        name_key = (memo if memo else exe, exe)

        if col == 0:
            # 프로세스 / 메모: 이름순
            return name_key
        elif col == 1:
            # 상태: 활성 -> 대기(카운트다운) -> 절전 -> 제외 -> 일시정지 순
            state_order = {
                "active": 0,
                "background": 1,
                "trimmed": 2,
                "bypass": 3,
                "paused": 4,
            }
            return (state_order.get(info.get("state_type", ""), 9), name_key)
        elif col == 2:
            # 절전 제외: 제외됨(True) vs 일반(False)
            return (0 if info.get("bypass", False) else 1, name_key)
        elif col == 3:
            # 오디오: 끔 -> 자동(음소거) -> 자동(소리켜짐) -> 켬
            mode = info.get("audio_mode", "auto")
            muted = bool(info.get("is_muted", False))
            if mode == "mute":
                audio_rank = 0
            elif mode == "auto" and muted:
                audio_rank = 1
            elif mode == "auto" and not muted:
                audio_rank = 2
            else:
                audio_rank = 3
            return (audio_rank, name_key)
        elif col == 4:
            # CPU / 코어 텍스트순
            return (info.get("cpu", ""), name_key)
        elif col == 5:
            # RAM 사용량(MB) 숫자 기준
            return (int(info.get("ram_mb", 0)), name_key)
        return name_key

    def _apply_current_sort(self, exes: list[str], report: dict) -> list[str]:
        return sorted(
            exes,
            key=lambda e: self._get_sort_key(e, report.get(e, {})),
            reverse=not self.sort_asc
        )

    def on_header_clicked(self, col: int):
        """컬럼 헤더 클릭 시 오름/내림/기본해제 3단 순환 정렬 (카운트다운 중 잠금)"""
        if self.has_countdown:
            self.tray_icon.showMessage(
                "정렬 일시 잠금",
                "백그라운드 카운트다운 진행 중에는 오류 방지를 위해 정렬이 잠깁니다.",
                QSystemTrayIcon.MessageIcon.Information,
                1500
            )
            return

        if col == 0:
            # 0번(프로세스 / 메모)은 기본이 오름차순이므로 클릭 시 내림차순 ↔ 기본 오름차순 전환
            if self.sort_col == 0 and self.sort_asc:
                self.sort_asc = False
            else:
                self.sort_col = 0
                self.sort_asc = True
        elif col == 5:
            # 5번(RAM)은 내림차순(▼) -> 오름차순(▲) -> 기본 정렬 해제 순환
            if self.sort_col != 5:
                self.sort_col = 5
                self.sort_asc = False
            elif not self.sort_asc:
                self.sort_asc = True
            else:
                self.reset_sort_to_default()
                return
        else:
            # 나머지 컬럼(상태, 절전 제외, 오디오, CPU)은 오름차순(▲) -> 내림차순(▼) -> 기본 정렬 해제 순환
            if self.sort_col != col:
                self.sort_col = col
                self.sort_asc = True
            elif self.sort_asc:
                self.sort_asc = False
            else:
                self.reset_sort_to_default()
                return

        self._update_header_sort_indicators()

        if self.row_exe_list and self.latest_report:
            sorted_exes = self._apply_current_sort(self.row_exe_list, self.latest_report)
            self._rebuild_table_rows(sorted_exes)
            self._refresh_cells_in_place(self.latest_report)

    def open_offline_manage_menu(self):
        """하단 미실행 게임 바에서 메모 편집 또는 등록 해제"""
        offline_exes = sorted(
            exe for exe in self.items.keys()
            if self.latest_report.get(exe, {}).get("state_type", "offline") == "offline"
        )
        if not offline_exes:
            return

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1E1E22;
                color: #F3F4F6;
                border: 1px solid #3F3F46;
                border-radius: 8px;
                padding: 6px;
            }
            QMenu::item {
                padding: 7px 16px;
                border-radius: 5px;
                font-size: 12px;
            }
            QMenu::item:selected {
                background-color: #3B82F6;
                color: #FFFFFF;
            }
        """)

        for exe in offline_exes:
            memo = self.items[exe].get("memo", "")
            label = f"{memo} ({exe})" if memo else exe
            sub = QMenu(label, menu)
            sub.setStyleSheet(menu.styleSheet())

            act_memo = QAction("✏️  메모 편집", sub)
            act_memo.triggered.connect(lambda _, e=exe: self.edit_item_memo(e))

            act_del = QAction("🗑️  등록 제거", sub)
            act_del.triggered.connect(lambda _, e=exe: self.toggle_whitelist_item(e))

            sub.addAction(act_memo)
            sub.addAction(act_del)
            menu.addMenu(sub)

        menu.exec(self.btn_manage_offline.mapToGlobal(self.btn_manage_offline.rect().bottomLeft()))

    def _update_hide_button_badge(self):
        cnt = len(self.hidden_windows)
        if cnt > 0:
            self.btn_hide_games.setText(f"👁️  숨김 ({cnt})")
            self.btn_hide_games.setObjectName("HideGamesBtnActive")
        else:
            self.btn_hide_games.setText("👁️  게임 숨기기")
            self.btn_hide_games.setObjectName("HideGamesBtn")
        self.btn_hide_games.style().unpolish(self.btn_hide_games)
        self.btn_hide_games.style().polish(self.btn_hide_games)

    def _build_hide_actions_into_menu(self, menu: QMenu):
        """상단 버튼 메뉴 및 트레이 서브메뉴에 등록된 게임의 숨김/복원 액션 동적 생성"""
        menu.clear()
        if not self.items:
            empty_act = QAction("등록된 게임이 없습니다", self)
            empty_act.setEnabled(False)
            menu.addAction(empty_act)
            return

        pid_map = get_pids_by_exe_names(set(self.items.keys()))
        for exe in sorted(self.items.keys()):
            memo = self.items[exe].get("memo", "")
            label = f"{memo} ({exe})" if memo else exe
            is_hidden = exe in self.hidden_windows
            is_running = len(pid_map.get(exe, set())) > 0

            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(is_hidden)
            if not is_running and not is_hidden:
                act.setText(f"{label} [미실행]")
                act.setEnabled(False)
            else:
                act.triggered.connect(lambda checked, e=exe: self.toggle_hide_game(e, checked))
            menu.addAction(act)

        if self.hidden_windows:
            menu.addSeparator()
            act_show_all = QAction("📤  숨긴 게임 모두 복원", self)
            act_show_all.triggered.connect(self.restore_all_hidden_windows)
            menu.addAction(act_show_all)

    def populate_hide_menu(self):
        self._build_hide_actions_into_menu(self.hide_menu)

    def populate_tray_hide_menu(self):
        self._build_hide_actions_into_menu(self.tray_hide_menu)

    def toggle_hide_game(self, exe_name: str, hide: bool):
        exe_name = exe_name.lower()
        if hide:
            pid_map = get_pids_by_exe_names({exe_name})
            pids = pid_map.get(exe_name, set())
            hwnds = find_top_windows_for_pids(pids, include_hidden=False)
            if not hwnds:
                QMessageBox.information(self, "숨기기 안내", f"[{exe_name}]의 표시 중인 창을 찾지 못했습니다.")
                return
            hidden_list = []
            for hwnd in hwnds:
                try:
                    win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
                    hidden_list.append(hwnd)
                except Exception:
                    pass
            if hidden_list:
                self.hidden_windows[exe_name] = hidden_list
        else:
            hwnds = self.hidden_windows.pop(exe_name, [])
            pid_map = get_pids_by_exe_names({exe_name})
            all_hwnds = set(hwnds) | set(find_top_windows_for_pids(pid_map.get(exe_name, set()), include_hidden=True))
            for hwnd in all_hwnds:
                try:
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                except Exception:
                    pass

        self._update_hide_button_badge()
        self.save_config()

    def restore_all_hidden_windows(self):
        """숨겨둔 모든 게임 창을 즉시 다시 화면에 복원"""
        if not self.hidden_windows:
            return
        targets = set(self.hidden_windows.keys())
        pid_map = get_pids_by_exe_names(targets)
        for exe in list(targets):
            saved_hwnds = self.hidden_windows.pop(exe, [])
            all_hwnds = set(saved_hwnds) | set(find_top_windows_for_pids(pid_map.get(exe, set()), include_hidden=True))
            for hwnd in all_hwnds:
                try:
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                except Exception:
                    pass
        self._update_hide_button_badge()
        self.save_config()

    def apply_aspect_preset(self, mode: str):
        for key, btn in self.preset_btns.items():
            btn.setChecked(key == mode)

        if mode == "portrait":
            self.right_card.show()
            self.resize(800, 900)
        elif mode == "wide":
            self.right_card.show()
            self.resize(1260, 680)
        elif mode == "mini":
            self.right_card.hide()
            self.resize(780, 460)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = event.size().width()

        if width < 1060 and not self._is_compact_mode:
            self._is_compact_mode = True
            self.body_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self.body_layout.setStretchFactor(self.left_card, 1)
            self.body_layout.setStretchFactor(self.right_card, 1)
            self.sub_lbl.hide()
        elif width >= 1060 and self._is_compact_mode:
            self._is_compact_mode = False
            self.body_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self.body_layout.setStretchFactor(self.left_card, 14)
            self.body_layout.setStretchFactor(self.right_card, 8)
            self.sub_lbl.show()

    def init_tray(self):
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self.app_icon)
        self.tray_icon.setToolTip("GameResourceManager")

        tray_menu = QMenu()
        tray_menu.setStyleSheet("""
            QMenu { background-color: #1E1E1E; color: #E5E7EB; border: 1px solid #333333; padding: 6px; }
            QMenu::item { padding: 7px 22px; border-radius: 5px; }
            QMenu::item:selected { background-color: #3B82F6; color: #FFFFFF; }
        """)

        action_show = QAction("창 열기", self)
        action_show.triggered.connect(self.show_normal_window)

        self.tray_hide_menu = QMenu("👁️  게임 숨기기 / 복원", tray_menu)
        self.tray_hide_menu.setStyleSheet(tray_menu.styleSheet())
        self.tray_hide_menu.aboutToShow.connect(self.populate_tray_hide_menu)

        self.tray_pause_action = QAction("전체 일시정지", self)
        self.tray_pause_action.triggered.connect(self.toggle_pause)

        action_trim = QAction("RAM 즉시 정리", self)
        action_trim.triggered.connect(self.trigger_trim_all_now)

        action_quit = QAction("안전 복구 후 완전 종료", self)
        action_quit.triggered.connect(self.safe_quit)

        tray_menu.addAction(action_show)
        tray_menu.addMenu(self.tray_hide_menu)
        tray_menu.addSeparator()
        tray_menu.addAction(self.tray_pause_action)
        tray_menu.addAction(action_trim)
        tray_menu.addSeparator()
        tray_menu.addAction(action_quit)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.tray_icon.show()

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.show_normal_window()

    def show_normal_window(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.activateWindow()

    def toggle_pause(self):
        self.is_paused = not self.is_paused
        self.worker.set_paused(self.is_paused)

        if self.is_paused:
            self.btn_settings.setText("⏸  일시정지")
            self.btn_settings.setObjectName("SettingsBtnPaused")
            self.act_pause.setText("▶  제어 재개")
            self.tray_pause_action.setText("제어 재개")
        else:
            self.btn_settings.setText("⚙️  설정")
            self.btn_settings.setObjectName("SettingsBtnActive")
            self.act_pause.setText("⏸  전체 일시정지")
            self.tray_pause_action.setText("전체 일시정지")

        self.btn_settings.style().unpolish(self.btn_settings)
        self.btn_settings.style().polish(self.btn_settings)

    def trigger_trim_all_now(self):
        self.worker.request_trim_all_now()

    def clear_all_bypass(self):
        changed = False
        for exe, cfg in self.items.items():
            if cfg.get("bypass", False):
                cfg["bypass"] = False
                changed = True
        if changed:
            self.save_config()
            self.worker.update_items(self.items)

    def toggle_windows_startup(self, checked: bool):
        ok, err = set_windows_startup(checked)
        if not ok:
            self.act_startup.setChecked(not checked)
            QMessageBox.warning(self, "시작프로그램 설정 오류", f"레지스트리 변경에 실패했습니다:\n{err}")

    def edit_item_memo(self, exe_name: str):
        if exe_name not in self.items:
            return
        curr_memo = self.items[exe_name].get("memo", "")
        dlg = QInputDialog(self)
        dlg.setWindowTitle("게임 메모 편집")
        dlg.setLabelText(f"[{exe_name}] 표시 이름 또는 메모를 입력하세요:")
        dlg.setTextValue(curr_memo)
        dlg.resize(360, 140)
        dlg.setStyleSheet("""
            QInputDialog { background-color: #1E1E22; color: #F3F4F6; }
            QLabel { color: #E5E7EB; font-size: 13px; }
            QLineEdit {
                background-color: #141416;
                border: 1px solid #3B82F6;
                border-radius: 6px;
                padding: 6px 10px;
                color: #FFFFFF;
                font-size: 13px;
            }
            QPushButton {
                background-color: #27272A;
                color: #F3F4F6;
                border: 1px solid #3F3F46;
                border-radius: 6px;
                padding: 5px 14px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #3B82F6; border-color: #3B82F6; }
        """)
        if dlg.exec() == QInputDialog.DialogCode.Accepted:
            new_memo = dlg.textValue().strip()
            self.items[exe_name]["memo"] = new_memo
            self.save_config()
            self.worker.update_items(self.items)
            self.filter_process_list(self.search_input.text())

    def on_table_double_clicked(self, row: int, col: int):
        if col == 0 and 0 <= row < len(self.row_exe_list):
            self.edit_item_memo(self.row_exe_list[row])

    def toggle_item_bypass(self, exe_name: str):
        if exe_name in self.items:
            self.items[exe_name]["bypass"] = not self.items[exe_name].get("bypass", False)
            self.save_config()
            self.worker.update_items(self.items)

    def cycle_item_audio_mode(self, exe_name: str):
        if exe_name not in self.items:
            return
        order = ["auto", "mute", "unmute"]
        curr = self.items[exe_name].get("audio_mode", "auto")
        next_mode = order[(order.index(curr) + 1) % len(order)]
        self.items[exe_name]["audio_mode"] = next_mode
        self.save_config()
        self.worker.update_items(self.items)

    def refresh_running_processes(self):
        system_ignore = {
            "svchost.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe",
            "smss.exe", "winlogon.exe", "dwm.exe", "explorer.exe", "taskhostw.exe",
            "runtimebroker.exe", "searchhost.exe", "ctfmon.exe", "conhost.exe",
            "system", "registry", "fontdrvhost.exe", "sihost.exe", "audiodg.exe",
            "shellexperiencehost.exe", "startmenuexperiencehost.exe", "textinputhost.exe",
            "widgetservice.exe", "widgets.exe", "securityhealthsystray.exe"
        }
        seen = set()
        for proc in psutil.process_iter(['name']):
            try:
                pname = proc.info['name']
                if pname and pname.lower().endswith(".exe"):
                    low = pname.lower()
                    if low not in system_ignore:
                        seen.add(low)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        self.all_running_exes = sorted(seen)
        self.filter_process_list(self.search_input.text())

    def filter_process_list(self, keyword: str):
        keyword = keyword.strip().lower()
        self.proc_list.clear()

        matched = [exe for exe in self.all_running_exes if keyword in exe]
        matched.sort(key=lambda x: (x not in self.items, x))

        for exe in matched:
            is_reg = exe in self.items
            memo = self.items[exe].get("memo", "") if is_reg else ""
            item = QListWidgetItem(self.proc_list)
            item.setSizeHint(QSize(0, 38))
            row_widget = ProcessRowWidget(
                exe_name=exe,
                is_registered=is_reg,
                memo=memo,
                on_toggle_callback=self.toggle_whitelist_item
            )
            self.proc_list.addItem(item)
            self.proc_list.setItemWidget(item, row_widget)

    def toggle_whitelist_item(self, exe_name: str):
        exe_name = exe_name.strip().lower()
        if exe_name in self.items:
            if exe_name in self.hidden_windows:
                self.toggle_hide_game(exe_name, False)
            del self.items[exe_name]
        else:
            self.items[exe_name] = {"memo": "", "bypass": False, "audio_mode": "auto"}

        self.save_config()
        self.worker.update_items(self.items)
        self.filter_process_list(self.search_input.text())

    def remove_selected_whitelist(self):
        row = self.status_table.currentRow()
        if row < 0 or row >= len(self.row_exe_list):
            return
        exe_name = self.row_exe_list[row]
        if exe_name in self.items:
            if exe_name in self.hidden_windows:
                self.toggle_hide_game(exe_name, False)
            del self.items[exe_name]
            self.save_config()
            self.worker.update_items(self.items)
            self.filter_process_list(self.search_input.text())

    def _rebuild_table_rows(self, exes: list[str]):
        """행 구성이 달라지거나 사용자가 헤더를 클릭했을 때만 위젯 구조 재구성"""
        selected_exe = None
        curr_row = self.status_table.currentRow()
        if 0 <= curr_row < len(self.row_exe_list):
            selected_exe = self.row_exe_list[curr_row]

        self.row_exe_list = list(exes)
        self.status_table.setRowCount(len(exes))

        for row_idx, exe in enumerate(exes):
            self.status_table.setCellWidget(row_idx, 0, ProcessMemoCell(exe, self.edit_item_memo))
            self.status_table.setCellWidget(row_idx, 1, StatusBadgeWidget())
            self.status_table.setCellWidget(row_idx, 2, BypassToggleCell(exe, self.toggle_item_bypass))
            self.status_table.setCellWidget(row_idx, 3, AudioToggleCell(exe, self.cycle_item_audio_mode))

            item_cpu = QTableWidgetItem("-")
            item_ram = QTableWidgetItem("-")
            item_ram.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.status_table.setItem(row_idx, 4, item_cpu)
            self.status_table.setItem(row_idx, 5, item_ram)

            if selected_exe == exe:
                self.status_table.selectRow(row_idx)

    def _refresh_cells_in_place(self, report: dict):
        """행 순서를 바꾸지 않고 기존 위젯의 내용과 스타일만 인플레이스 갱신"""
        for row_idx, exe in enumerate(self.row_exe_list):
            info = report.get(exe)
            if not info:
                continue
            state_type = info["state_type"]
            is_offline = (state_type == "offline")

            memo_cell = self.status_table.cellWidget(row_idx, 0)
            if isinstance(memo_cell, ProcessMemoCell):
                memo_cell.update_content(info["memo"], is_offline)

            badge_cell = self.status_table.cellWidget(row_idx, 1)
            if isinstance(badge_cell, StatusBadgeWidget):
                badge_cell.update_status(info["status"], state_type)

            bypass_cell = self.status_table.cellWidget(row_idx, 2)
            if isinstance(bypass_cell, BypassToggleCell):
                bypass_cell.update_bypass(info["bypass"])

            audio_cell = self.status_table.cellWidget(row_idx, 3)
            if isinstance(audio_cell, AudioToggleCell):
                audio_cell.update_audio(state_type, info["audio_mode"], info["is_muted"])

            item_cpu = self.status_table.item(row_idx, 4)
            if item_cpu:
                if item_cpu.text() != info["cpu"]:
                    item_cpu.setText(info["cpu"])
                item_cpu.setForeground(QColor("#D1D5DB" if not is_offline else "#6B7280"))

            ram_mb = info["ram_mb"]
            ram_str = f"{ram_mb:,} MB" if ram_mb > 0 else "-"
            item_ram = self.status_table.item(row_idx, 5)
            if item_ram:
                if item_ram.text() != ram_str:
                    item_ram.setText(ram_str)
                item_ram.setForeground(QColor("#60A5FA" if state_type == "trimmed" else "#9CA3AF"))

    def update_status_table(self, report: dict):
        self.latest_report = report

        # 숨겨둔 게임이 외부에서 종료(offline)된 경우 숨김 목록에서 자동 정리
        for exe in list(self.hidden_windows.keys()):
            if report.get(exe, {}).get("state_type") == "offline":
                self.hidden_windows.pop(exe, None)
                self._update_hide_button_badge()
                self.save_config()

        total_cnt = len(report)
        active_or_bypass_cnt = sum(1 for v in report.values() if v["state_type"] in ("active", "bypass"))
        bg_cnt = sum(1 for v in report.values() if v["state_type"] == "background")
        trimmed_cnt = sum(1 for v in report.values() if v["state_type"] == "trimmed")

        self.card_total.set_value(f"{total_cnt} 개")
        self.card_active.set_value(f"{active_or_bypass_cnt} 개")
        self.card_bg.set_value(f"{bg_cnt} 개")
        self.card_trimmed.set_value(f"{trimmed_cnt} 개")

        # 옵션 B: 카운트다운(background) 진행 중 여부에 따라 정렬 잠금 상태 동기화
        self.has_countdown = (bg_cnt > 0)
        if self.has_countdown:
            self.lbl_sort_lock.show()
            self.status_table.horizontalHeader().setToolTip("카운트다운 진행 중에는 오류 방지를 위해 정렬이 잠깁니다.")
        else:
            self.lbl_sort_lock.hide()
            self.status_table.horizontalHeader().setToolTip("클릭하여 오름차순/내림차순 정렬 (3회 클릭 또는 정렬 초기화로 해제)")

        # 실행 중 항목과 미실행(offline) 항목 완전 분리
        running_exes = [k for k, v in report.items() if v["state_type"] != "offline"]
        offline_exes = sorted(k for k, v in report.items() if v["state_type"] == "offline")

        # 하단 미실행 바 업데이트
        if offline_exes:
            names = [
                f"{report[e]['memo']}({e})" if report[e].get("memo") else e
                for e in offline_exes
            ]
            self.lbl_offline_summary.setText(f"미실행 ({len(offline_exes)}): {', '.join(names)}")
            self.offline_bar.show()
        else:
            self.offline_bar.hide()

        # 테이블은 실행 중 항목만 노출
        if not running_exes:
            self.row_exe_list = []
            self.status_table.setRowCount(0)
            if total_cnt == 0:
                self.lbl_empty_title.setText("등록된 게임이 없습니다")
                self.lbl_empty_sub.setText("실행 중인 프로세스 목록에서 [+ 추가] 버튼을 눌러 등록하세요.")
            else:
                self.lbl_empty_title.setText("실행 중인 등록 게임이 없습니다")
                self.lbl_empty_sub.setText("등록된 게임이 실행되면 자동으로 실시간 상태가 표시됩니다.")
            self.table_stack.setCurrentIndex(1)
            return

        self.table_stack.setCurrentIndex(0)

        # 실행 중 게임 집합이 바뀌었을 때만(신규 실행/종료) 현재 정렬 기준으로 재구성하고,
        # 평소 0.25초 주기에는 행 순서를 절대 움직이지 않음
        if set(running_exes) != set(self.row_exe_list):
            sorted_exes = self._apply_current_sort(running_exes, report)
            self._rebuild_table_rows(sorted_exes)

        self._refresh_cells_in_place(report)

    def closeEvent(self, event):
        """창 닫기(X) 클릭 시 실수 종료 방지를 위해 시스템 트레이로 숨김"""
        if self.force_quit:
            event.accept()
            return
        event.ignore()
        self.hide()
        self.tray_icon.showMessage(
            "GameResourceManager",
            "백그라운드 트레이에서 계속 실행 중입니다. 완전 종료는 트레이 아이콘 우클릭 메뉴를 이용하세요.",
            QSystemTrayIcon.MessageIcon.Information,
            2000
        )

    def safe_quit(self):
        if self.force_quit:
            return
        self.force_quit = True
        self.restore_all_hidden_windows()
        self.worker.stop()
        self.tray_icon.hide()
        QApplication.quit()

    def apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #121212;
            }
            QWidget {
                color: #F3F4F6;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
                font-size: 13px;
            }
            QLabel {
                background-color: transparent;
            }
            QFrame#CardFrame {
                background-color: #1E1E1E;
                border: 1px solid #2A2A2D;
                border-radius: 12px;
            }
            QFrame#StatCard {
                background-color: #1A1A1D;
                border: 1px solid #2A2A2D;
                border-radius: 10px;
            }
            QLabel#HeaderTitle {
                font-size: 16px;
                font-weight: bold;
                color: #FFFFFF;
            }
            QLabel#SubTitle {
                font-size: 12px;
                color: #9CA3AF;
            }
            QLabel#SectionTitle {
                font-size: 14px;
                font-weight: bold;
                color: #F3F4F6;
            }
            QPushButton#InlineIconBtn {
                background-color: #222226;
                color: #D1D5DB;
                border: 1px solid #333338;
                border-radius: 5px;
                font-size: 11px;
                padding: 0px;
            }
            QPushButton#InlineIconBtn:hover {
                background-color: #3B82F6;
                color: #FFFFFF;
                border: 1px solid #3B82F6;
            }
            QPushButton#PresetBtn {
                background-color: #18181B;
                color: #9CA3AF;
                border: 1px solid #2E2E32;
                font-size: 11px;
                font-weight: bold;
                padding: 3px 10px;
                border-radius: 6px;
            }
            QPushButton#PresetBtn:hover {
                background-color: #27272A;
                color: #F3F4F6;
            }
            QPushButton#PresetBtn:checked {
                background-color: #1E3A8A;
                color: #93C5FD;
                border: 1px solid #3B82F6;
            }
            QPushButton#SecondaryBtn {
                background-color: #27272A;
                color: #E4E4E7;
                border: 1px solid #3F3F46;
                border-radius: 7px;
                font-weight: bold;
                padding: 4px 12px;
            }
            QPushButton#SecondaryBtn:hover {
                background-color: #323236;
                border-color: #52525B;
            }
            QPushButton#DangerBtn {
                background-color: #2A1919;
                color: #F87171;
                border: 1px solid #7F1D1D;
                border-radius: 7px;
                font-weight: bold;
                padding: 4px 12px;
            }
            QPushButton#DangerBtn:hover {
                background-color: #991B1B;
                color: #FFFFFF;
            }
            QPushButton#HideGamesBtn {
                background-color: #27272A;
                color: #E4E4E7;
                border: 1px solid #3F3F46;
                border-radius: 7px;
                font-size: 13px;
                font-weight: bold;
                padding: 5px 18px 5px 12px;
            }
            QPushButton#HideGamesBtn:hover {
                background-color: #323236;
                border-color: #52525B;
            }
            QPushButton#HideGamesBtn::menu-indicator {
                subcontrol-origin: padding;
                subcontrol-position: right center;
                right: 10px;
            }
            QPushButton#HideGamesBtnActive {
                background-color: #134E4A;
                color: #2DD4BF;
                border: 1px solid #0D9488;
                border-radius: 7px;
                font-size: 13px;
                font-weight: bold;
                padding: 5px 18px 5px 12px;
            }
            QPushButton#HideGamesBtnActive:hover {
                background-color: #0F766E;
                color: #FFFFFF;
            }
            QPushButton#HideGamesBtnActive::menu-indicator {
                subcontrol-origin: padding;
                subcontrol-position: right center;
                right: 10px;
            }
            QPushButton#SettingsBtnActive {
                background-color: #3B82F6;
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                font-size: 13px;
                font-weight: bold;
                padding: 5px 18px 5px 12px;
            }
            QPushButton#SettingsBtnActive:hover {
                background-color: #2563EB;
            }
            QPushButton#SettingsBtnActive::menu-indicator {
                subcontrol-origin: padding;
                subcontrol-position: right center;
                right: 10px;
            }
            QPushButton#SettingsBtnPaused {
                background-color: #D97706;
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                font-size: 13px;
                font-weight: bold;
                padding: 5px 18px 5px 12px;
            }
            QPushButton#SettingsBtnPaused:hover {
                background-color: #B45309;
            }
            QPushButton#SettingsBtnPaused::menu-indicator {
                subcontrol-origin: padding;
                subcontrol-position: right center;
                right: 10px;
            }
            QLineEdit {
                background-color: #141416;
                border: 1px solid #2E2E32;
                border-radius: 8px;
                padding: 7px 12px;
                color: #F3F4F6;
                font-size: 13px;
            }
            QLineEdit:focus {
                border: 1px solid #3B82F6;
                background-color: #18181B;
            }
            QListWidget {
                background-color: #141416;
                border: 1px solid #2A2A2D;
                border-radius: 8px;
                padding: 4px;
                outline: none;
            }
            QListWidget::item {
                border-bottom: 1px solid #1F1F23;
                border-radius: 6px;
            }
            QListWidget::item:hover {
                background-color: #1F1F24;
            }
            QTableWidget {
                background-color: #141416;
                alternate-background-color: #18181B;
                border: 1px solid #2A2A2D;
                border-radius: 8px;
                outline: none;
            }
            QTableWidget::item {
                padding: 4px 10px;
                border-bottom: 1px solid #1E1E22;
            }
            QTableWidget::item:selected {
                background-color: #1E293B;
                color: #FFFFFF;
            }
            QHeaderView::section {
                background-color: #202024;
                color: #9CA3AF;
                font-weight: bold;
                font-size: 12px;
                padding: 8px 6px;
                border: none;
                border-bottom: 1px solid #2E2E32;
            }
            QHeaderView::section:hover {
                background-color: #27272C;
                color: #F3F4F6;
            }
            QScrollBar:vertical {
                background: #141416;
                width: 8px;
                margin: 2px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #333338;
                min-height: 24px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical:hover {
                background: #4B5563;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar:horizontal {
                background: #141416;
                height: 8px;
                margin: 2px;
                border-radius: 4px;
            }
            QScrollBar::handle:horizontal {
                background: #333338;
                min-width: 24px;
                border-radius: 4px;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
        """)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = GameResourceManagerApp()
    shutdown_filter = WindowsShutdownEventFilter(window.restore_all_hidden_windows)
    app.installNativeEventFilter(shutdown_filter)
    if "--minimized" not in sys.argv:
        window.show()
    sys.exit(app.exec())