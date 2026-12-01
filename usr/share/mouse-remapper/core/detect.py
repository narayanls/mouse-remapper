"""Detecção do botão do mouse e gravação de teclas direto do teclado (evdev)."""

import select
import threading
import time

import evdev
from evdev import ecodes as e

from .i18n import _
from .keys import is_button


class ButtonDetector:
    def __init__(self, paths, callback, timeout: float = 15.0):
        """callback(code | None, error | None) é chamado na thread de detecção."""
        self.paths = list(paths)
        self.callback = callback
        self.timeout = timeout
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def cancel(self):
        self._stop.set()
        self._thread.join(timeout=1.0)

    def _run(self):
        devs, code, error = [], None, None
        try:
            for path in self.paths:
                try:
                    devs.append(evdev.InputDevice(path))
                except OSError as exc:
                    error = _("No access to {path} ({error}).").format(path=path, error=exc.strerror)
            if not devs:
                raise RuntimeError(error or _("Mouse not found."))
            error = None
            deadline = time.monotonic() + self.timeout
            while code is None and not self._stop.is_set():
                if time.monotonic() > deadline:
                    error = _("Timed out: no button was pressed.")
                    break
                ready, _w, _x = select.select(devs, [], [], 0.25)
                for dev in ready:
                    try:
                        for ev in dev.read():
                            if ev.type == e.EV_KEY and ev.value == 1:
                                code = ev.code
                                break
                    except BlockingIOError:
                        pass
                    if code is not None:
                        break
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
        finally:
            for dev in devs:
                dev.close()
        if not self._stop.is_set():
            self.callback(code, error)


class _Keyboard:
    __slots__ = ("dev", "want_grab", "grabbed")

    def __init__(self, dev: evdev.InputDevice, want_grab: bool):
        self.dev = dev
        self.want_grab = want_grab
        self.grabbed = False


class KeyRecorder:
    """Grava teclas lendo os teclados físicos, sem passar pelo compositor.

    Pelo GTK a janela só recebe o que o compositor deixa passar: no GNOME,
    Super + H minimiza a janela e o aplicativo recebe apenas o Super (o mesmo
    vale para Super + qualquer atalho do sistema, Alt + Tab etc.). Aqui os nós
    /dev/input do teclado são lidos diretamente e, enquanto a gravação dura,
    capturados com exclusividade (grab): nenhum atalho do sistema é disparado.

    O grab de cada teclado só é feito quando não há teclas pressionadas nele,
    para o compositor não ficar com uma tecla "presa".
    """

    def __init__(self, nodes, on_key, on_error, idle_timeout: float = 30.0):
        """nodes: [(caminho, grab)] — ver devices.keyboard_nodes().

        on_key(code, pressed) e on_error(mensagem) são chamados na thread de
        leitura; quem usa deve repassar para a thread da interface.
        """
        self.nodes = list(nodes)
        self.on_key = on_key
        self.on_error = on_error
        self.idle_timeout = idle_timeout
        self._kbds: list[_Keyboard] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> bool:
        """Abre os teclados. Retorna False se nenhum teclado puder ser lido
        (sem permissão, por exemplo) — nesse caso use a captura do GTK."""
        for path, grab in self.nodes:
            try:
                self._kbds.append(_Keyboard(evdev.InputDevice(path), grab))
            except OSError:
                continue
        if not any(k.want_grab for k in self._kbds):
            self._close_all()
            return False
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)

    # ------------------------------------------------------------ interno
    @staticmethod
    def _try_grab(kbd: _Keyboard):
        try:
            if not kbd.dev.active_keys():
                kbd.dev.grab()
                kbd.grabbed = True
        except OSError:
            kbd.want_grab = False  # ex.: EBUSY, outro programa já capturou

    def _drop(self, kbd: _Keyboard):
        self._kbds.remove(kbd)
        try:
            kbd.dev.close()
        except OSError:
            pass

    def _close_all(self):
        for kbd in self._kbds:
            try:
                if kbd.grabbed:
                    kbd.dev.ungrab()
            except OSError:
                pass
            try:
                kbd.dev.close()
            except OSError:
                pass
        self._kbds = []

    def _run(self):
        error = None
        last_key = time.monotonic()
        try:
            while not self._stop.is_set():
                for kbd in self._kbds:
                    if kbd.want_grab and not kbd.grabbed:
                        self._try_grab(kbd)
                if not self._kbds:
                    error = _("Keyboard disconnected during recording.")
                    break
                ready, _w, _x = select.select([k.dev for k in self._kbds], [], [], 0.1)
                if not ready:
                    if time.monotonic() - last_key > self.idle_timeout:
                        error = _("Recording timed out: no key was pressed.")
                        break
                    continue
                ready_ids = {id(d) for d in ready}
                for kbd in [k for k in self._kbds if id(k.dev) in ready_ids]:
                    try:
                        events = list(kbd.dev.read())
                    except BlockingIOError:
                        continue
                    except OSError:  # teclado desconectado
                        self._drop(kbd)
                        continue
                    for ev in events:
                        if self._stop.is_set():
                            break
                        # value: 1 = pressionada, 0 = solta, 2 = repetição (ignorada)
                        if ev.type != e.EV_KEY or ev.value not in (0, 1):
                            continue
                        if ev.code <= 0 or is_button(ev.code):
                            continue  # cliques do mouse (ex.: no botão "cancelar")
                        last_key = time.monotonic()
                        self.on_key(ev.code, ev.value == 1)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
        finally:
            self._close_all()
        if error and not self._stop.is_set():
            self.on_error(error)
