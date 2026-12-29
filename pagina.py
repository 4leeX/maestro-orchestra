"""python pagina.py — abre a tela de configuração do orquestrador no navegador (Ctrl+C fecha)."""
import json, re, secrets, sys, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import catalogo
import historico
import orq
import sessoes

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
            self.reply(200, orq.measure_all(incluir_claude=True, usar_cache=False))
        elif self.path == "/cota?so=agy":
            self.reply(200, orq.measure_all(incluir_claude=False))
        elif self.path == "/catalogo":
            self.reply(200, catalogo.list_all())
        elif self.path.startswith("/historico/stream"):
            from urllib.parse import parse_qs, urlparse
            import time
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            tok = qs.get("token", [""])[0]
            if self.headers.get("Host") != f"127.0.0.1:{PORT}" or tok != TOKEN:
                return self.reply(403, {"erro": "acesso negado"})
            pasta_q = qs.get("pasta", [""])[0] or None
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last_sig = None
            last_ativos_json = None
            try:
                for _ in range(180):  # ~3 min por conexão; EventSource reconecta sozinho
                    info = historico.list_active(pasta_q)
                    cur_sig = info.get("sig")
                    cur_ativos_json = json.dumps(info.get("ativos") or [], ensure_ascii=False)
                    if cur_sig != last_sig or cur_ativos_json != last_ativos_json:
                        payload = json.dumps(
                            {
                                "ativos": info.get("ativos") or [],
                                "sig": cur_sig,
                                "changed": last_sig is not None and cur_sig != last_sig,
                                "ultimoProjeto": info.get("ultimoProjeto"),
                            },
                            ensure_ascii=False,
                        )
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_sig = cur_sig
                        last_ativos_json = cur_ativos_json
                    else:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    time.sleep(1.0)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return
        elif self.path == "/historico/ultimos":
            self.reply(200, historico.last_used())
        elif self.path.startswith("/sessoes/agy"):
            agy, agy_erro = sessoes.list_agy()
            self.reply(200, {"antigravity": agy, "agy_erro": agy_erro})
        elif self.path.startswith("/sessoes"):
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            dias = int(qs.get("dias", ["1"])[0] or "1")
            limite = int(qs.get("limite", ["40"])[0] or "40")
            self.reply(200, sessoes.list_all(dias=dias, limite=limite, incluir_agy=False))
        else:
            self.reply(404, {})

    def do_POST(self):
        if not self.local():
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            pasta = data.get("pasta") or None
            if self.path == "/config":
                orq.save(data)
                return self.reply(200, {"ok": True})
            elif self.path == "/projeto/status":
                return self.reply(200, orq.claude_local_status(data["pasta"]))
            elif self.path == "/projeto/resync":
                cfg = orq.load()
                proj = next((v for k, v in cfg.get("projetos", {}).items() if orq.Path(k).resolve() == orq.Path(data["pasta"]).resolve()), None)
                if proj is None:
                    return self.reply(400, {"erro": "projeto não cadastrado"})
                orq.sync_claude_local(data["pasta"], proj.get("ligado", True), proj.get("regras_extras", ""))
                return self.reply(200, orq.claude_local_status(data["pasta"]))
            elif self.path == "/catalogo/projeto":
                return self.reply(200, catalogo.list_project(data["pasta"]))
            elif self.path == "/catalogo/analisar":
                return self.reply(200, catalogo.analyze_project(data["pasta"]))
            elif self.path == "/catalogo/analise-config":
                return self.reply(200, catalogo.set_analysis_model(data["modelo"]))
            elif self.path == "/catalogo/salvar":
                return self.reply(200, catalogo.save_skill(data["id"], data["conteudo"], folder=pasta))
            elif self.path == "/catalogo/ativar":
                return self.reply(200, catalogo.toggle_item(data["id"], data["ativo"], folder=pasta))
            elif self.path == "/catalogo/lixeira":
                return self.reply(200, catalogo.trash_item(data["id"], folder=pasta))
            elif self.path == "/catalogo/restaurar":
                return self.reply(200, catalogo.restore_item(data["id"], folder=pasta))
            elif self.path == "/catalogo/excluir":
                return self.reply(200, catalogo.delete_permanent(data["id"], folder=pasta))
            elif self.path == "/catalogo/copiar":
                return self.reply(200, catalogo.copy_skill(data["id"], data["destino"], folder=pasta))
            elif self.path == "/catalogo/abrir":
                return self.reply(200, catalogo.open_folder(data["id"], folder=pasta))
            elif self.path == "/historico":
                return self.reply(200, historico.list_project(data["pasta"], days=data.get("dias")))
            elif self.path == "/historico/ativos":
                return self.reply(200, historico.list_active(data.get("pasta")))
            elif self.path == "/historico/limpar":
                return self.reply(200, historico.clean_old(data.get("dias", 30)))
            elif self.path == "/sessoes/config":
                return self.reply(200, sessoes.save_config(data))
            elif self.path == "/sessoes/meta":
                return self.reply(200, sessoes.save_local_meta(data["origem"], data["id"], data.get("titulo"), data.get("grupo")))
            elif self.path == "/sessoes/handoff":
                return self.reply(200, sessoes.generate_handoff(data["origem"], data["id"], usar_gemini=bool(data.get("usar_gemini"))))
            elif self.path == "/sessoes/abrir-nova":
                return self.reply(200, sessoes.open_new_session(data["destino"], data["handoff"], pasta=pasta, titulo=data.get("titulo")))
            elif self.path == "/sessoes/lixeira":
                return self.reply(200, sessoes.trash_session(data["id"]))
            elif self.path == "/sessoes/restaurar":
                return self.reply(200, sessoes.restore_session(data["id"]))
            elif self.path == "/sessoes/excluir":
                return self.reply(200, sessoes.delete_permanent(data["id"]))
            elif self.path == "/sessoes/pendente/dispensar":
                return self.reply(200, sessoes.dismiss_pending(data["id"]))
            elif self.path == "/sessoes/agy/atualizar":
                return self.reply(200, sessoes.update_agy(
                    data["id"],
                    title=data.get("titulo"),
                    archived=data.get("arquivada"),
                    pinned=data.get("fixada"),
                    starred=data.get("favorita"),
                    tags=data.get("tags"),
                    group_id=data.get("grupo"),
                ))
            elif self.path == "/sessoes/agy/deletar":
                return self.reply(200, sessoes.delete_agy(data["id"]))
            else:
                return self.reply(404, {"erro": "rota não encontrada"})
        except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError) as error:
            return self.reply(400, {"erro": str(error)})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    import threading, time

    def _watch_sessions():
        time.sleep(10)
        while True:
            try:
                sessoes.check_auto_handoff()
                intervalo = max(5, int(sessoes.get_config().get("intervalo_checagem_s", 15)))
            except Exception:
                intervalo = 15
            time.sleep(intervalo)

    threading.Thread(target=_watch_sessions, daemon=True).start()
    ThreadingHTTPServer.allow_reuse_address = False  # on Windows it would let two servers share the port
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Tela em http://127.0.0.1:{PORT} (Ctrl+C fecha)")
    if "--sem-abrir" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
