"""Motor Win32 puro via ctypes: janelas, teclado/mouse SendInput e diálogos padrão."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from dataclasses import dataclass
from typing import Callable

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Tornar o processo DPI-aware para evitar desvios de coordenadas em telas com escala (125%/150%)
try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


SW_RESTORE = 9
SW_MAXIMIZE = 3
SW_SHOW = 5

WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_SETTEXT = 0x000C
WM_CLOSE = 0x0010
WM_HSCROLL = 0x0114
WM_VSCROLL = 0x0115
BM_CLICK = 0x00F5

SB_LINEUP = 0
SB_LINELEFT = 0
SB_LINEDOWN = 1
SB_LINERIGHT = 1
SB_PAGEUP = 2
SB_PAGELEFT = 2
SB_PAGEDOWN = 3
SB_PAGERIGHT = 3
SB_TOP = 6
SB_LEFT = 6
SB_BOTTOM = 7
SB_RIGHT = 7

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_MAP: dict[str, int] = {
    "BACK": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "ALT": 0x12,
    "ESC": 0x1B,
    "SPACE": 0x20,
    "PGUP": 0x21,
    "PGDN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "DELETE": 0x2E,
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E}


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ULONG_PTR),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


@dataclass
class WindowInfo:
    hwnd: int
    class_name: str
    title: str
    left: int
    top: int
    right: int
    bottom: int
    visible: bool
    pid: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


def encontrar_pids_por_nome(nome_exe: str) -> list[int]:
    """Localiza PIDs de processos ativos pelo nome do executável (case-insensitive)."""
    TH32CS_SNAPPROCESS = 0x00000002
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return []
    pids: list[int] = []
    alvo = nome_exe.lower()
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                if pe.szExeFile.lower() == alvo:
                    pids.append(int(pe.th32ProcessID))
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return pids


def get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def get_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def send_wm_gettext(hwnd: int) -> str:
    length = user32.SendMessageW(hwnd, WM_GETTEXTLENGTH, 0, 0)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.SendMessageW(hwnd, WM_GETTEXT, length + 1, buf)
    return buf.value


def send_wm_settext(hwnd: int, text: str) -> None:
    user32.SendMessageW(hwnd, WM_SETTEXT, 0, ctypes.c_wchar_p(text))


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def is_window_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(hwnd))


def get_window_pid(hwnd: int) -> int:
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def info_janela(hwnd: int) -> WindowInfo:
    left, top, right, bottom = get_window_rect(hwnd)
    return WindowInfo(
        hwnd=hwnd,
        class_name=get_class_name(hwnd),
        title=get_window_text(hwnd),
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        visible=is_window_visible(hwnd),
        pid=get_window_pid(hwnd),
    )


def enumerar_janelas_topo(pid: int | None = None, somente_visiveis: bool = True) -> list[WindowInfo]:
    resultados: list[WindowInfo] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        if somente_visiveis and not is_window_visible(hwnd):
            return True
        wpid = get_window_pid(hwnd)
        if pid is not None and wpid != pid:
            return True
        resultados.append(info_janela(hwnd))
        return True

    user32.EnumWindows(EnumProc(callback), 0)
    return resultados


def enumerar_filhos(hwnd_pai: int, somente_visiveis: bool = True) -> list[WindowInfo]:
    resultados: list[WindowInfo] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        if somente_visiveis and not is_window_visible(hwnd):
            return True
        resultados.append(info_janela(hwnd))
        return True

    user32.EnumChildWindows(hwnd_pai, EnumProc(callback), 0)
    return resultados


def encontrar_filho(
    hwnd_pai: int,
    class_name: str | None = None,
    title_contains: str | None = None,
    somente_visiveis: bool = True,
) -> WindowInfo | None:
    for w in enumerar_filhos(hwnd_pai, somente_visiveis=somente_visiveis):
        if class_name and w.class_name != class_name:
            continue
        if title_contains and title_contains.lower() not in w.title.lower():
            continue
        return w
    return None


def posicionar_janela(hwnd: int, x: int, y: int, width: int, height: int) -> None:
    """Posiciona e redimensiona a janela apenas se ainda não estiver na geometria desejada.

    Evita redimensionamentos redundantes no Delphi VCL (reduzindo risco de EAccessViolation em TStyleHook).
    """
    atual = info_janela(hwnd)
    if (
        abs(atual.left - x) <= 10
        and abs(atual.top - y) <= 10
        and abs(atual.width - width) <= 20
        and abs(atual.height - height) <= 20
    ):
        return
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.2)
    user32.MoveWindow(hwnd, int(x), int(y), int(width), int(height), True)
    time.sleep(0.35)


def focar_janela(hwnd: int, maximizar: bool = False) -> None:
    if maximizar and not user32.IsZoomed(hwnd):
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        time.sleep(0.25)
    elif user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.2)

    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return

    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.18)


def fechar_janela(hwnd: int) -> None:
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)


def posicao_cursor() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return (int(pt.x), int(pt.y))


def mover_mouse(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))


def _send_mouse_flag(flags: int, mouse_data: int = 0) -> None:
    inp = INPUT(type=INPUT_MOUSE)
    inp.union.mi = MOUSEINPUT(dx=0, dy=0, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def clicar(x: int, y: int, botao: str = "left", duplo: bool = False, pausa: float = 0.06) -> None:
    mover_mouse(x, y)
    time.sleep(0.05)
    down = MOUSEEVENTF_RIGHTDOWN if botao == "right" else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if botao == "right" else MOUSEEVENTF_LEFTUP
    vezes = 2 if duplo else 1
    for i in range(vezes):
        _send_mouse_flag(down)
        time.sleep(0.03)
        _send_mouse_flag(up)
        if i == 0 and duplo:
            time.sleep(0.06)
    if pausa > 0:
        time.sleep(pausa)


def rolar_mouse(x: int, y: int, cliques: int = -3) -> None:
    """Rola a roda do mouse na posição (x, y). Negativo = para baixo, positivo = para cima."""
    mover_mouse(x, y)
    time.sleep(0.04)
    delta = int(cliques * 120) & 0xFFFFFFFF
    _send_mouse_flag(MOUSEEVENTF_WHEEL, mouse_data=delta)
    time.sleep(0.12)


def rolar_vertical(hwnd: int, direcao: str = "pagedown", pausa: float = 0.2) -> None:
    mapa = {
        "top": SB_TOP,
        "bottom": SB_BOTTOM,
        "pageup": SB_PAGEUP,
        "pagedown": SB_PAGEDOWN,
        "lineup": SB_LINEUP,
        "linedown": SB_LINEDOWN,
    }
    cmd = mapa[direcao.lower()]
    user32.SendMessageW(hwnd, WM_VSCROLL, cmd, 0)
    if pausa > 0:
        time.sleep(pausa)


def rolar_horizontal(hwnd: int, direcao: str = "pageright", pausa: float = 0.2) -> None:
    mapa = {
        "left": SB_LEFT,
        "right": SB_RIGHT,
        "pageleft": SB_PAGELEFT,
        "pageright": SB_PAGERIGHT,
        "lineleft": SB_LINELEFT,
        "lineright": SB_LINERIGHT,
    }
    cmd = mapa[direcao.lower()]
    user32.SendMessageW(hwnd, WM_HSCROLL, cmd, 0)
    if pausa > 0:
        time.sleep(pausa)


def _vk_para_tecla(tecla: str) -> int:
    t = tecla.upper()
    if t in VK_MAP:
        return VK_MAP[t]
    if len(t) == 1 and ("A" <= t <= "Z" or "0" <= t <= "9"):
        return ord(t)
    raise ValueError(f"Tecla desconhecida: {tecla}")


def _send_key_vk(vk: int, key_up: bool = False) -> None:
    flags = 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def pressionar_tecla(tecla: str, pausa: float = 0.08) -> None:
    vk = _vk_para_tecla(tecla)
    _send_key_vk(vk, key_up=False)
    time.sleep(0.03)
    _send_key_vk(vk, key_up=True)
    if pausa > 0:
        time.sleep(pausa)


def atalho(*teclas: str, pausa: float = 0.12) -> None:
    vks = [_vk_para_tecla(t) for t in teclas]
    for vk in vks:
        _send_key_vk(vk, key_up=False)
        time.sleep(0.025)
    time.sleep(0.03)
    for vk in reversed(vks):
        _send_key_vk(vk, key_up=True)
        time.sleep(0.025)
    if pausa > 0:
        time.sleep(pausa)


def digitar_texto(texto: str, intervalo: float = 0.01) -> None:
    for ch in texto:
        code = ord(ch)
        inp_down = INPUT(type=INPUT_KEYBOARD)
        inp_down.union.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
        inp_up = INPUT(type=INPUT_KEYBOARD)
        inp_up.union.ki = KEYBDINPUT(
            wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0
        )
        user32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(INPUT))
        user32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(INPUT))
        if intervalo > 0:
            time.sleep(intervalo)


def clicar_botao_win32(hwnd_botao: int) -> None:
    user32.PostMessageW(hwnd_botao, BM_CLICK, 0, 0)


def aguardar_condicao(fn: Callable[[], object], timeout: float, intervalo: float = 0.25) -> object:
    inicio = time.monotonic()
    while time.monotonic() - inicio < timeout:
        res = fn()
        if res:
            return res
        time.sleep(intervalo)
    return None


def preencher_dialogo_salvar_como(hwnd_dialog: int, caminho_destino: str) -> bool:
    """Preenche o diálogo padrão Windows (#32770) 'Salvar como' e confirma o salvamento."""
    focar_janela(hwnd_dialog)
    time.sleep(0.25)

    filhos = enumerar_filhos(hwnd_dialog, somente_visiveis=True)
    # No diálogo moderno/clássico #32770 do Windows, o campo de nome é Edit (dentro de ComboBoxEx32/ComboBox)
    edits = [f for f in filhos if f.class_name == "Edit"]
    edit_alvo: WindowInfo | None = None
    for e in edits:
        # Evita o campo de busca no canto superior direito (geralmente menor ou muito acima)
        if e.width >= 150:
            edit_alvo = e
    if edit_alvo is None and edits:
        edit_alvo = edits[-1]

    if edit_alvo is not None:
        clicar(*edit_alvo.center)
        time.sleep(0.1)
        atalho("CTRL", "A")
        send_wm_settext(edit_alvo.hwnd, caminho_destino)
        time.sleep(0.15)
        # Confirma que o texto foi aplicado; se não, digita via Unicode
        atual = send_wm_gettext(edit_alvo.hwnd)
        if caminho_destino.lower() not in atual.lower():
            atalho("CTRL", "A")
            digitar_texto(caminho_destino, intervalo=0.005)
            time.sleep(0.15)
    else:
        digitar_texto(caminho_destino, intervalo=0.005)
        time.sleep(0.15)

    # Tenta clicar no botão "Salvar" / "&Salvar" / "&Save"
    botoes = [f for f in filhos if f.class_name == "Button"]
    for b in botoes:
        t = b.title.replace("&", "").strip().lower()
        if t in {"salvar", "save", "ok"}:
            clicar(*b.center)
            return True

    pressionar_tecla("ENTER")
    return True
