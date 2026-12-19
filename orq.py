"""orq.py quota | config [--dir pasta] | run <agente> "<tarefa>" [--dir pasta] | test"""
import json, os, re, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("ORQ_HOME") or Path.home())  # ORQ_HOME: tests only
CONFIG = HOME / ".claude" / "orquestrador.json"
AGENTS = HOME / ".claude" / "agents"
AGY = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"


def call(cmd, cwd=None, timeout=900):
    return subprocess.run(cmd, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def _iso_time(value):
    """Normalize epoch seconds or ISO string to ISO-8601 UTC string."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _window_label(win):
    return {"5h": "5 horas", "five_hour": "5 horas", "weekly": "Semanal", "seven_day": "Semanal", "semanal": "Semanal"}.get(win, win)


def _window_order(win):
    return {"5h": 0, "five_hour": 0, "weekly": 1, "seven_day": 1, "semanal": 1}.get(win, 2)


def agy_groups(data):
    """All quota groups from `agy -p /usage --output-format json`, with used fraction and reset time."""
    groups = []
    for g in data["command"]["data"]["groups"]:
        name = g.get("name") or "Outro"
        low = name.lower()
        cor = "gemini" if "gemini" in low else ("claude" if "claude" in low else "outro")
        janelas = []
        for b in g.get("buckets", []):
            win = b.get("window") or b.get("id", "")
            janelas.append({
                "janela": win,
                "rotulo": _window_label(win),
                "usado": max(0.0, min(1.0, 1 - b["remaining_fraction"])),
                "redefine": _iso_time(b.get("reset_time")),
            })
        janelas.sort(key=lambda j: _window_order(j["janela"]))
        groups.append({"id": f"agy:{name}", "nome": name, "cor": cor, "janelas": janelas})
    return groups


def claude_group(stream):
    """Quota group from Claude Code `rate_limit_event`, with used fraction and reset time when available."""
    for line in stream.splitlines():
        if '"rate_limit_event"' in line:
            windows = json.loads(line)["rate_limit_info"]["unifiedWindows"]
            janelas = []
            for key, w in windows.items():
                reset = w.get("resetsAt") or w.get("reset_at") or w.get("resetTime") or w.get("reset_time")
                janelas.append({
                    "janela": key,
                    "rotulo": _window_label(key),
                    "usado": max(0.0, min(1.0, w["utilization"])),
                    "redefine": _iso_time(reset),
                })
            janelas.sort(key=lambda j: _window_order(j["janela"]))
            return {"id": "claude-code", "nome": "Claude Code", "cor": "claude", "janelas": janelas}
    raise ValueError("sem rate_limit_event")


def gemini_windows(data):
    """Used fraction per Gemini window: {'5h': ..., 'semanal': ...}."""
    key_map = {"gemini-5h": "5h", "gemini-weekly": "semanal"}
    return {key_map[b["id"]]: max(0.0, min(1.0, 1 - b["remaining_fraction"]))
            for g in data["command"]["data"]["groups"]
            for b in g["buckets"] if b["id"] in key_map}


def gemini_free(data):
    """Fraction left in the tightest Gemini window."""
    return 1 - max(gemini_windows(data).values())


def claude_windows(stream):
    """Used fraction per Claude window: {'5h': ..., 'semanal': ...}."""
    key_map = {"five_hour": "5h", "seven_day": "semanal"}
    for line in stream.splitlines():
        if '"rate_limit_event"' in line:
            windows = json.loads(line)["rate_limit_info"]["unifiedWindows"]
            return {key_map[k]: max(0.0, min(1.0, w["utilization"]))
                    for k, w in windows.items() if k in key_map}
    raise ValueError("sem rate_limit_event")


def claude_free(stream):
    return 1 - max(claude_windows(stream).values())


NAMES = ("explorer", "implementer", "test-runner", "reviewer", "verifier")
CLAUDE_MODELS = ("haiku", "sonnet", "opus", "inherit")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SIDES = ("auto", "claude", "gemini", "oposto")
GEMINI = re.compile(r"gemini-(4-)?(hydrogen|carbon|helium)-(low|medium|high|xhigh)")
FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def load():
    """The single config; whatever it lacks comes from the agent files."""
    config = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    for key, value in (("min_livre", .1), ("falhas", 2), ("revisar_outro_lado", True), ("gemini", {}),
                       ("projetos", {}), ("agentes", {})):
        config.setdefault(key, value)
    config.setdefault("fluxo", [{"agente": n, "lado": {"reviewer": "oposto", "verifier": "claude"}.get(n, "auto")}
                                for n in NAMES])
    for name in NAMES:
        path = AGENTS / f"{name}.md"
        if name not in config["agentes"] and path.exists():
            text = path.read_text(encoding="utf-8")
            front = FRONT.match(text)
            field = lambda k: (re.search(rf"^{k}:\s*(\S+)", front.group(1), re.M) or [None, None])[1]
            config["agentes"][name] = {"modelo": field("model") or "inherit", "esforco": field("effort") or "medium",
                                       "instrucoes": text[front.end():].strip()}
    return config


def check(ok, message):
    if not ok:
        raise ValueError(message)


def check_gemini(models):
    for name, model in models.items():
        check(name in NAMES[:4] and GEMINI.fullmatch(model), f"modelo Gemini inválido para {name}: {model}")


def save(config):
    """Validate everything, then write the config and update the agent files."""
    check(0 <= config["min_livre"] <= 1 and int(config["falhas"]) >= 1, "regras fora do limite")
    check_gemini(config["gemini"])
    if config.get("analise_modelo"):
        check(GEMINI.fullmatch(config["analise_modelo"]),
              f"modelo Gemini inválido para análise: {config['analise_modelo']}")
    for step in config["fluxo"]:
        check(step["agente"] in NAMES and step["lado"] in SIDES, "fluxo inválido")
    for folder, project in config["projetos"].items():
        check(Path(folder).is_absolute() and Path(folder).is_dir(), f"pasta não existe: {folder}")
        check_gemini(project.get("gemini", {}))
        check(all(n in NAMES and m in CLAUDE_MODELS for n, m in project.get("claude", {}).items()),
              "modelo Claude inválido no projeto")
    files = {}
    for name, agent in config["agentes"].items():
        check(name in NAMES and agent["modelo"] in CLAUDE_MODELS and agent["esforco"] in EFFORTS
              and agent["instrucoes"].strip(), f"agente inválido: {name}")
        path = AGENTS / f"{name}.md"
        text = path.read_text(encoding="utf-8")
        front = FRONT.match(text)
        head = front.group(1)
        for key, value in (("model", agent["modelo"]), ("effort", agent["esforco"])):
            head, found = re.subn(rf"^{key}:.*$", f"{key}: {value}", head, flags=re.M)
            head += "" if found else f"\n{key}: {value}"
        new = f"---\n{head}\n---\n\n{agent['instrucoes'].strip()}\n"
        if new != text:
            files[path] = (text, new)
    for path, (old, new) in files.items():
        path.with_suffix(".md.bak").write_text(old, encoding="utf-8")
        path.write_text(new, encoding="utf-8")
    temp = CONFIG.with_suffix(".tmp")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(CONFIG)


def effective(folder):
    """Global config with the overrides of the project that contains folder."""
    config = load()
    here = Path(folder or ".").resolve()
    matches = [p for p in config["projetos"] if here.is_relative_to(Path(p).resolve())]
    project = config["projetos"][max(matches, key=len)] if matches else {}
    config["gemini"] = {**config["gemini"], **project.get("gemini", {})}
    config["ligado"] = project.get("ligado", True)
    config["claude"] = {n: a["modelo"] for n, a in config["agentes"].items()} | project.get("claude", {})
    return config


def measure_all(incluir_claude=True):
    """All quota groups (optionally Claude Code + every group returned by agy), with used fraction and reset times."""
    grupos = []
    if incluir_claude:
        # Claude Code (spends ~1k Haiku tokens; neutral cwd and no tools/settings keep it that small)
        try:
            out = call(
                ["claude", "-p", "OK", "--model", "haiku", "--output-format", "stream-json", "--verbose",
                 "--setting-sources", "", "--strict-mcp-config", "--tools", "", "--system-prompt", "Reply OK.",
                 "--no-session-persistence", "--disable-slash-commands"],
                cwd=tempfile.gettempdir(), timeout=120).stdout
            grupos.append(claude_group(out))
        except Exception:
            grupos.append({"id": "claude-code", "nome": "Claude Code", "cor": "claude", "janelas": None})

    # agy (free, returns Gemini Models, Claude and GPT models, and any future group)
    try:
        data = json.loads(call([str(AGY), "-p", "/usage", "--output-format", "json"], timeout=90).stdout)
        grupos.extend(agy_groups(data))
    except Exception:
        grupos.append({"id": "agy:erro", "nome": "agy (Gemini / outros)", "cor": "gemini", "janelas": None})

    return {"grupos": grupos}


def measure_detail():
    """Used fraction per side and window: {'gemini': {'5h': x, 'semanal': y}, 'claude': ...}."""
    probes = {
        "gemini": lambda: gemini_windows(json.loads(call(
            [str(AGY), "-p", "/usage", "--output-format", "json"], timeout=90).stdout)),
        # spends ~1k Haiku tokens; neutral cwd and no tools/settings keep it that small
        "claude": lambda: claude_windows(call(
            ["claude", "-p", "OK", "--model", "haiku", "--output-format", "stream-json", "--verbose",
             "--setting-sources", "", "--strict-mcp-config", "--tools", "", "--system-prompt", "Reply OK.",
             "--no-session-persistence", "--disable-slash-commands"],
            cwd=tempfile.gettempdir(), timeout=120).stdout),
    }
    detail = {}
    for side, probe in probes.items():
        try:
            detail[side] = probe()
        except Exception:
            detail[side] = None
    return detail


def measure():
    """Free fraction per side; None when it could not be read."""
    return {side: (1 - max(w.values()) if w else None) for side, w in measure_detail().items()}


def quota():
    for side, free in measure().items():
        print(f"{side}: {'desconhecida' if free is None else f'{free:.0%} livre'}")


def prompt_for(agent, task):
    text = (AGENTS / f"{agent}.md").read_text(encoding="utf-8")
    body = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    tools = re.search(r"^tools:(.*)$", text, re.M)
    if tools and "Edit" not in tools.group(1):
        body += "\nSomente leitura: não crie, altere nem apague nada.\n"
    return f"{body}\n## Tarefa\n{task}"


def run(agent, task, folder):
    config = effective(folder)
    model = config["gemini"].get(agent)
    if not config["ligado"]:
        sys.exit("ERRO: orquestrador desligado neste projeto")
    if not model or not GEMINI.fullmatch(model):
        sys.exit(f"ERRO: sem modelo Gemini permitido para '{agent}' (nunca Claude/GPT/Neon)")
    cmd = [str(AGY), "--model", model, "--output-format", "json", "-p", prompt_for(agent, task)]
    if agent in ("implementer", "test-runner"):
        cmd[1:1] = ["--mode", "accept-edits"]
    try:
        done = call(cmd, cwd=folder)
        data = json.loads(done.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as error:
        sys.exit(f"ERRO: agy falhou ({type(error).__name__})")
    if data.get("status") != "SUCCESS" or not data.get("response", "").strip():
        sys.exit(f"ERRO: agy {data.get('status')}: {data.get('error') or done.stderr[-500:]}")
    usage = data.get("usage", {})
    print(data["response"].strip())
    print(f"\n[{model} | entrada {usage.get('input_tokens')} saída {usage.get('output_tokens')}]")


def test():
    groups = [{"buckets": [{"id": "gemini-5h", "remaining_fraction": .8},
                           {"id": "gemini-weekly", "remaining_fraction": .6},
                           {"id": "3p-5h", "remaining_fraction": .1}]}]
    assert round(gemini_free({"command": {"data": {"groups": groups}}}), 2) == .6
    assert round(gemini_windows({"command": {"data": {"groups": groups}}})["semanal"], 2) == .4
    ag = agy_groups({"command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": .6, "reset_time": "2026-12-25T16:41:38Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": .8, "reset_time": "2026-12-19T16:04:20Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": .5, "reset_time": "2026-12-25T17:16:11Z"}]},
    ]}}})
    assert len(ag) == 2 and ag[0]["janelas"][0]["janela"] == "5h" and ag[0]["janelas"][0]["redefine"] == "2026-12-19T16:04:20Z"
    assert ag[1]["nome"] == "Claude and GPT models" and round(ag[1]["janelas"][0]["usado"], 2) == .5
    event = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": .2, "resetsAt": 1797696000}, "seven_day": {"utilization": .9}}}}
    assert round(claude_free(json.dumps(event, separators=(",", ":"))), 2) == .1
    assert round(claude_windows(json.dumps(event, separators=(",", ":")))["5h"], 2) == .2
    assert claude_group(json.dumps(event, separators=(",", ":")))["janelas"][0]["redefine"].endswith("Z")
    with tempfile.TemporaryDirectory() as tmp:
        global CONFIG, AGENTS
        real, CONFIG, AGENTS = (CONFIG, AGENTS), Path(tmp, "c.json"), Path(tmp)
        Path(tmp, "explorer.md").write_text("---\nname: explorer\nmodel: haiku\n---\n\nOi.\n", encoding="utf-8")
        config = load()
        config["agentes"]["explorer"]["modelo"] = "sonnet"
        config["projetos"] = {tmp: {"claude": {"explorer": "opus"}}}
        save(config)
        assert "model: sonnet" in Path(tmp, "explorer.md").read_text(encoding="utf-8")
        assert effective(tmp)["claude"]["explorer"] == "opus"
        config["analise_modelo"] = "gemini-4-hydrogen-low"
        save(config)
        config["analise_modelo"] = "claude-opus-5-5-low"
        try:
            save(config)
            raise AssertionError("aceitou Claude na análise")
        except ValueError:
            pass
        config["analise_modelo"] = "gemini-4-hydrogen-low"
        config["gemini"] = {"explorer": "claude-opus-5-5-low"}
        try:
            save(config)
            raise AssertionError("aceitou Claude no Gemini")
        except ValueError:
            pass
        CONFIG, AGENTS = real
    print("ok")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    folder = None
    if "--dir" in args:
        i = args.index("--dir")
        folder, args = args[i + 1], args[:i] + args[i + 2:]
    if args == ["quota"]:
        quota()
    elif args == ["config"]:
        config = effective(folder)
        del config["agentes"], config["projetos"]
        print(json.dumps(config, ensure_ascii=False))
    elif args == ["test"]:
        test()
    elif len(args) == 3 and args[0] == "run":
        run(args[1], args[2], folder)
    else:
        sys.exit(__doc__)
