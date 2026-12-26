"""Atualizações a partir dos releases do GitHub (sem dependência de GTK).

Fluxo:
  1. fetch_latest() consulta a API do GitHub e devolve o último release
     (rascunhos e pré-lançamentos são ignorados pela própria API).
  2. A versão do release vem do nome do pacote anexado
     (mouse-remapper-<pkgver>-<pkgrel>-any.pkg.tar.zst); se não houver pacote,
     usa a tag (v1.2.0 ou 1.2.0). is_newer() compara com installed_version(),
     que pergunta ao pacman o que está de fato instalado.
  3. download() baixa o pacote para ~/.cache/mouse-remapper/updates e confere o
     tamanho e o SHA-256 informados pelo GitHub.
  4. install() instala com "pkexec pacman -U", que pede a senha numa janela
     do sistema (polkit). Sem agente de autenticação na sessão (comum em Niri,
     Hyprland, Sway…), abre um terminal e instala com "sudo pacman -U".
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import APP_NAME, VERSION
from .i18n import _

REPO = "narayanls/mouse-remapper"
API_LATEST = os.environ.get("MOUSE_REMAPPER_UPDATE_URL",  # permite testar com outro servidor
                            f"https://api.github.com/repos/{REPO}/releases/latest")
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
INSTALL_DIR = Path("/usr/share/mouse-remapper")
TIMEOUT = 20
CHUNK = 64 * 1024
TERMINAL_START_TIMEOUT = 30  # segundos para o terminal começar a rodar o script

PACKAGE_RE = re.compile(
    r"^mouse-remapper-(?P<pkgver>[^-]+)-(?P<pkgrel>[^-]+)-any\.pkg\.tar\.(?:zst|xz)$")


class UpdateError(Exception):
    """Falha com mensagem pronta para mostrar ao usuário."""


class UpdateCancelled(Exception):
    pass


@dataclass
class Release:
    version: str          # pkgver, para exibir (ex.: 1.2.0)
    full_version: str     # pkgver-pkgrel quando há pacote, para comparar (ex.: 1.2.0-1)
    page_url: str
    notes: str
    asset_name: str | None = None
    asset_url: str | None = None
    asset_size: int = 0
    sha256: str | None = None


# ------------------------------------------------------------------ versões
def parse_version(value: str) -> tuple[tuple[int, ...], int | None]:
    """'v1.10.2' -> ((1, 10, 2), None); '1.10.2-3' -> ((1, 10, 2), 3)."""
    value = value.strip().lstrip("vV").split(":")[-1]  # ignora a época do pacman
    ver, _sep, rel = value.partition("-")
    numbers = tuple(int(n) for n in re.findall(r"\d+", ver))
    rel_match = re.match(r"\d+", rel)
    return numbers, int(rel_match.group()) if rel_match else None


def is_newer(remote: str, local: str) -> bool:
    """O pkgrel só desempata quando as duas versões o informam."""
    (r_ver, r_rel), (l_ver, l_rel) = parse_version(remote), parse_version(local)
    if r_ver != l_ver:
        return r_ver > l_ver
    return r_rel is not None and l_rel is not None and r_rel > l_rel


def installed_version() -> str:
    """Versão instalada segundo o pacman (ex.: '1.2.0-1').

    É a fonte confiável: não depende do código já carregado na memória.
    Rodando pelo código-fonte (ou sem pacman), usa a constante VERSION.
    """
    if install_support() != "source" and shutil.which("pacman"):
        try:
            result = subprocess.run(["pacman", "-Q", "mouse-remapper"],
                                    capture_output=True, text=True, timeout=10)
            parts = result.stdout.split()
            if result.returncode == 0 and len(parts) == 2:
                return parts[1]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return VERSION


def display_version(full: str) -> str:
    """'1.2.0-1' -> '1.2.0' (o pkgrel só interessa para comparar)."""
    return full.split(":")[-1].split("-")[0]


# ------------------------------------------------------------------ consulta
def _open(url: str, accept: str):
    req = urllib.request.Request(url, headers={
        "Accept": accept,
        "User-Agent": f"mouse-remapper/{VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    return urllib.request.urlopen(req, timeout=TIMEOUT)


def fetch_latest() -> Release:
    try:
        with _open(API_LATEST, "application/vnd.github+json") as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(_("No release has been published yet.")) from exc
        if exc.code in (403, 429):
            raise UpdateError(_("GitHub is limiting requests right now. Try again later.")) from exc
        raise UpdateError(_("Could not check for updates (HTTP {code}).").format(code=exc.code)) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError(
            _("Could not check for updates. Check your internet connection.")) from exc

    tag_version = str(data.get("tag_name") or "").lstrip("vV")
    release = Release(
        version=tag_version,
        full_version=tag_version,
        page_url=str(data.get("html_url") or RELEASES_PAGE),
        notes=str(data.get("body") or "").strip(),
    )
    for asset in data.get("assets") or []:
        match = PACKAGE_RE.match(str(asset.get("name", "")))
        if not match:
            continue
        digest = str(asset.get("digest") or "")
        release.version = match["pkgver"]
        release.full_version = f'{match["pkgver"]}-{match["pkgrel"]}'
        release.asset_name = asset["name"]
        release.asset_url = asset.get("browser_download_url")
        release.asset_size = int(asset.get("size") or 0)
        release.sha256 = digest[7:].lower() if digest.startswith("sha256:") else None
        break
    if not release.version:
        raise UpdateError(_("The latest release has no version number."))
    return release


# --------------------------------------------------------------- instalação
def install_support() -> str:
    """'ok' ou o motivo de não poder instalar: 'source', 'pacman', 'pkexec'."""
    here = Path(__file__).resolve().parent.parent
    if here != INSTALL_DIR:
        return "source"
    if not shutil.which("pacman"):
        return "pacman"
    if not shutil.which("pkexec") and not _terminal_commands():
        return "pkexec"
    return "ok"


def _download_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
    return Path(base) / "mouse-remapper" / "updates"


def download(release: Release, progress=None, cancel: threading.Event | None = None) -> Path:
    """Baixa o pacote. progress(fração 0..1 ou None) é chamado na thread atual."""
    if not release.asset_url or not release.asset_name:
        raise UpdateError(_("This release has no package to install."))

    directory = _download_dir()
    shutil.rmtree(directory, ignore_errors=True)  # sobras de tentativas antigas
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / release.asset_name
    partial = target.with_name(target.name + ".part")

    sha = hashlib.sha256()
    received = 0
    try:
        with _open(release.asset_url, "application/octet-stream") as resp, open(partial, "wb") as fh:
            total = release.asset_size or int(resp.headers.get("Content-Length") or 0)
            while True:
                if cancel is not None and cancel.is_set():
                    raise UpdateCancelled()
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                fh.write(chunk)
                sha.update(chunk)
                received += len(chunk)
                if progress:
                    progress(received / total if total else None)
    except UpdateCancelled:
        partial.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError) as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError(_("The download failed. Check your internet connection.")) from exc

    if release.asset_size and received != release.asset_size:
        partial.unlink(missing_ok=True)
        raise UpdateError(_("The download is incomplete. Try again."))
    if release.sha256 and sha.hexdigest() != release.sha256:
        partial.unlink(missing_ok=True)
        raise UpdateError(_("The downloaded file is corrupted (checksum mismatch). Try again."))
    partial.rename(target)
    return target


def install(package: Path, on_terminal=None) -> None:
    """Instala o pacote com pacman, pedindo a senha de administrador.

    Tenta primeiro a janela de senha do sistema (pkexec) e, se ela não existir
    nesta sessão, um terminal com sudo. on_terminal() é chamado na thread atual
    logo antes de abrir o terminal, para a interface avisar o usuário.
    """
    pacman = shutil.which("pacman")
    if not pacman:
        raise UpdateError(_("Automatic installation requires pacman and pkexec."))
    command = [pacman, "-U", "--noconfirm", str(package)]
    keep_package = False
    try:
        if _install_with_pkexec(command):
            return
        if on_terminal:
            on_terminal()
        code = _run_in_terminal(command)
        if code is None:
            keep_package = True  # o comando mostrado abaixo precisa do arquivo
            raise UpdateError(
                _("The system has no password dialog (polkit agent) and no terminal could be "
                  "opened. Install it manually with:") + "\n" + shlex.join(["sudo", *command]))
        if code != 0:
            raise UpdateError(_("The installation was not completed in the terminal."))
    finally:
        if not keep_package:
            package.unlink(missing_ok=True)


def _install_with_pkexec(command: list[str]) -> bool:
    """True se instalou; False se não há como pedir a senha por uma janela."""
    pkexec = shutil.which("pkexec")
    if not pkexec:
        return False
    try:
        # Sem agente gráfico, o pkexec tentaria pedir a senha em /dev/tty: falha
        # se o app foi aberto pelo menu e, se foi aberto por um terminal, fica
        # esperando a senha onde o usuário não está olhando.
        result = subprocess.run([pkexec, "--disable-internal-agent", *command],
                                capture_output=True, text=True)
    except OSError:
        return False
    if result.returncode == 0:
        return True

    detail = result.stderr.strip()
    # 126: janela de senha cancelada. 127: senha recusada OU pkexec sem condições
    # de perguntar (sem agente polkit, sem D-Bus…); só este último vai ao terminal.
    if result.returncode == 126 or (result.returncode == 127 and "Not authorized" in detail):
        raise UpdateError(_("Authorization was not granted."))
    if result.returncode == 127:
        return False
    output = (detail or result.stdout.strip()).splitlines()
    raise UpdateError(_("pacman could not install the update:") + "\n" + "\n".join(output[-6:]))


# ------------------------------------------------- instalação pelo terminal
# Terminais conhecidos, em ordem de preferência, e as opções que vêm antes do
# comando a executar.
TERMINALS = {
    # O Zashterminal digita o comando no shell do usuário (bash, fish…). O "exec"
    # troca esse shell pelo script, e a aba fecha quando ele termina.
    "zashterminal": ["--new-window", "--no-close-after-execute", "-e", "exec"],
    "xdg-terminal-exec": [],
    "konsole": ["-e"],
    "gnome-terminal": ["--"],
    "ptyxis": ["--"],
    "kgx": ["--"],
    "xfce4-terminal": ["-x"],
    "mate-terminal": ["-x"],
    "alacritty": ["-e"],
    "kitty": [],
    "foot": [],
    "ghostty": ["-e"],
    "wezterm": ["start", "--"],
    "tilix": ["-e"],
    "terminator": ["-x"],
    "xterm": ["-e"],
}

# O resultado vem por arquivos, e não pelo código de saída do terminal: muitos
# terminais usam uma instância única, e o comando que os abre retorna na hora.
_TERMINAL_SCRIPT = r"""#!/usr/bin/env bash
folder=__FOLDER__
# Se a pasta sumiu, o app já desistiu deste terminal: não instala nada.
echo "$$" > "$folder/pid" || exit 1
reported=
report() {
    [ -n "$reported" ] && return
    reported=1
    echo "$1" > "$folder/exit.tmp" && mv "$folder/exit.tmp" "$folder/exit"
}
trap 'report 130' EXIT
trap 'exit 130' HUP INT TERM
printf '%s\n\n' __TITLE__
__COMMAND__
code=$?
report "$code"
if [ "$code" -ne 0 ]; then
    echo
    while read -r -t 0.1 -n 1024 _; do :; done  # descarta o que já foi digitado
    read -r -p __PROMPT__ _
fi
"""


def _terminal_commands() -> list[list[str]]:
    """Terminais instalados, começando pelo da variável $TERMINAL."""
    try:
        preferred = shlex.split(os.environ.get("TERMINAL", ""))
    except ValueError:
        preferred = []
    commands = []
    if preferred and shutil.which(preferred[0]):
        commands.append(preferred + TERMINALS.get(os.path.basename(preferred[0]), ["-e"]))
    for name, options in TERMINALS.items():
        if shutil.which(name) and [name, *options] not in commands:
            commands.append([name, *options])
    return commands


def _run_in_terminal(command: list[str]) -> int | None:
    """Roda o comando como administrador num terminal e espera ele terminar.

    Devolve o código de saída, ou None se nenhum terminal pôde ser aberto.
    """
    elevate = "sudo" if shutil.which("sudo") else "pkexec"  # no terminal, o pkexec tem /dev/tty
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = runtime_dir if runtime_dir and os.path.isdir(runtime_dir) else None
    for terminal in _terminal_commands():
        # Pasta só do usuário (0700) e nova a cada tentativa: apagá-la impede que
        # um terminal lento comece a instalar depois que o app já desistiu dele.
        with tempfile.TemporaryDirectory(prefix="mouse-remapper-", dir=base,
                                         ignore_cleanup_errors=True) as folder:
            script = Path(folder) / "install.sh"
            script.write_text(
                _TERMINAL_SCRIPT
                .replace("__FOLDER__", shlex.quote(folder))
                .replace("__TITLE__", shlex.quote(_("Updating {app}").format(app=APP_NAME)))
                .replace("__PROMPT__", shlex.quote(_("Press Enter to close…") + " "))
                .replace("__COMMAND__", shlex.join([elevate, *command])),
                encoding="utf-8")
            try:
                process = subprocess.Popen([*terminal, "bash", str(script)],
                                           stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                continue
            code = _wait_script(process, Path(folder))
            if code is not None:
                return code
    return None


def _wait_script(process: subprocess.Popen, folder: Path) -> int | None:
    """Código de saída do script, ou None se o terminal não chegou a executá-lo."""
    deadline = time.monotonic() + TERMINAL_START_TIMEOUT
    while True:
        opened = process.poll()
        pid = _read_int(folder / "pid")
        alive = pid is not None and _is_alive(pid)
        code = _read_int(folder / "exit")  # lido por último: vale mais que os outros
        if code is not None:
            return code
        if pid is None:
            if opened not in (None, 0) or time.monotonic() > deadline:
                return None
        elif not alive:
            return 130  # o terminal foi fechado à força, sem registrar o resultado
        time.sleep(0.3)


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True
