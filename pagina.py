"""python pagina.py — abre a tela de configuração do orquestrador no navegador (Ctrl+C fecha)."""
import json, re, secrets, sys, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import orq

PORT = 8765
TOKEN = secrets.token_urlsafe(16)


def gemini_models():
    try:
        found = re.findall(r"^(gemini-(?:4-)?(?:hydrogen|carbon|helium)-\w+)",
                           orq.call([str(orq.AGY), "models"], timeout=60).stdout, re.M)
    except (OSError, orq.subprocess.TimeoutExpired):
        found = []
    return found or sorted(set(orq.load()["gemini"].values()))


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def local(self, token=True):
        # Host blocks DNS rebinding; the token blocks other sites posting here.
        ok = self.headers.get("Host") == f"127.0.0.1:{PORT}" and (not token or self.headers.get("X-Token") == TOKEN)
        if not ok:
            self.reply(403, {"erro": "acesso negado (recarregue a página)"})
        return ok

    def do_GET(self):
        if self.path == "/":
            if self.local(token=False):
                page = Path(__file__).with_name("pagina.html").read_text(encoding="utf-8")
                self.reply(200, page.replace("__TOKEN__", TOKEN), "text/html")
        elif not self.local():
            return
        elif self.path == "/config":
            self.reply(200, {"config": orq.load(), "modelos": gemini_models()})
        elif self.path == "/cota":
            self.reply(200, orq.measure_all(incluir_claude=True))
        elif self.path == "/cota?so=agy":
            self.reply(200, orq.measure_all(incluir_claude=False))
        else:
            self.reply(404, {})

    def do_POST(self):
        if not self.local():
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            orq.save(data)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            return self.reply(400, {"erro": str(error)})
        self.reply(200, {"ok": True})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer.allow_reuse_address = False  # on Windows it would let two servers share the port
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Tela em http://127.0.0.1:{PORT} (Ctrl+C fecha)")
    if "--sem-abrir" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
