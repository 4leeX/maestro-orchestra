"""abrir_maestro.pyw — inicia o maestro-orchestra sem janela de terminal e abre no navegador.
Se já estiver rodando na porta 8765, apenas abre o navegador.
"""
import socket, subprocess, sys, time, webbrowser
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}"
HERE = Path(__file__).resolve().parent


def is_running():
    try:
        with socket.create_connection((HOST, PORT), timeout=0.4):
            return True
    except OSError:
        return False


def main():
    if is_running():
        webbrowser.open(URL)
        return

    # Usa pythonw.exe (sem console) para rodar pagina.py em segundo plano
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    runner = str(pythonw if pythonw.exists() else exe)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [runner, str(HERE / "pagina.py"), "--sem-abrir"],
        cwd=str(HERE),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )

    # Aguarda o servidor subir (até ~5s) antes de abrir o navegador
    for _ in range(25):
        if is_running():
            break
        time.sleep(0.2)
    webbrowser.open(URL)


if __name__ == "__main__":
    main()
