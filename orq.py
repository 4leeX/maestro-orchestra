"""orq.py quota | config [--dir pasta] | run <agente> "<tarefa>" [--dir pasta] | test"""
import json, os, re, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("ORQ_HOME") or Path.home())  # ORQ_HOME: tests only
CONFIG = HOME / ".claude" / "orquestrador.json"
AGENTS = HOME / ".claude" / "agents"
HISTORY = HOME / ".claude" / "orquestrador-historico.jsonl"
ACTIVE = HOME / ".claude" / "orquestrador-ativos.json"
CLAUDE_QUOTA_CACHE = Path(tempfile.gettempdir()) / "maestro-claude-quota-cache.json"
CLAUDE_QUOTA_TTL = 180  # 3 minutes
AGY = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"


def call(cmd, cwd=None, timeout=180):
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
LOCAL_START = "<!-- maestro-orchestra:inicio -->"
LOCAL_END = "<!-- maestro-orchestra:fim -->"
LOCAL_BLOCK = re.compile(rf"\n?{re.escape(LOCAL_START)}.*?{re.escape(LOCAL_END)}\n?", re.S)


def _detect_project_info(root):
    """Lightweight pure-Python detection (0 tokens): stack, validation command and ignore dirs."""
    stacks, cmds = [], []
    pkg_path = root / "package.json"
    if pkg_path.exists():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            pkg = {}
        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        scripts = pkg.get("scripts", {})
        if "next" in deps:
            stacks.append("Next.js")
        elif "react" in deps:
            stacks.append("React")
        elif "vue" in deps:
            stacks.append("Vue")
        if "express" in deps:
            stacks.append("Express")
        if "typescript" in deps or (root / "tsconfig.json").exists():
            stacks.append("TypeScript")
        if not stacks:
            stacks.append("Node.js")
        if "test" in scripts and "no test specified" not in str(scripts["test"]):
            cmds.append("npm test")
        if "typecheck" in scripts:
            cmds.append("npm run typecheck")
        elif (root / "tsconfig.json").exists():
            cmds.append("npx tsc --noEmit")
        if "lint" in scripts and not cmds:
            cmds.append("npm run lint")

    comp_path = root / "composer.json"
    if comp_path.exists():
        text = comp_path.read_text(encoding="utf-8", errors="replace")
        stacks.append("Laravel / PHP" if "laravel/framework" in text else "PHP")
        cmds.append("php artisan test" if (root / "artisan").exists() else "php -l <arquivo>")

    if (root / "pyproject.toml").exists() or (root / "requirements.txt").exists() or any(root.glob("*.py")):
        stacks.append("Python")
        if (root / "orq.py").exists():
            cmds.append("python orq.py test")
        elif any(root.glob("test_*.py")) or (root / "tests").is_dir():
            cmds.append("python -m pytest -q")

    if (root / "go.mod").exists():
        stacks.append("Go")
        cmds.append("go test ./...")
    if (root / "Cargo.toml").exists():
        stacks.append("Rust")
        cmds.append("cargo test")
    if not stacks and any(root.glob("*.html")):
        stacks.append("HTML/JS")

    ignores = [d + "/" for d in ("node_modules", "vendor", ".next", "dist", "build", "storage", "__pycache__", ".venv", ".git")
               if (root / d).exists()]
    return (
        " / ".join(dict.fromkeys(stacks)) or "não detectada",
        " · ".join(f"`{c}`" for c in cmds[:2]) or "definir conforme o projeto",
        ", ".join(f"`{i}`" for i in ignores),
    )


def _project_agent_denies(root):
    sl = root / ".claude" / "settings.local.json"
    if not sl.exists():
        return []
    try:
        data = json.loads(sl.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return []
    return [str(r) for r in data.get("permissions", {}).get("deny", []) if "Agent(" in str(r)]


def claude_local_status(folder):
    """Status of CLAUDE.local.md, .gitignore coverage and blocked agents for a project."""
    root = Path(folder)
    if not root.is_dir():
        return {"existe": False, "ignorado": False, "bloqueios": [], "temGit": False}
    tem_git = (root / ".git").exists()
    gi = root / ".gitignore"
    ignorado = False
    if gi.exists():
        for ln in gi.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip().lstrip("/")
            if s.lower() == "claude.local.md":
                ignorado = True
                break
    return {
        "existe": (root / "CLAUDE.local.md").exists(),
        "ignorado": ignorado,
        "bloqueios": _project_agent_denies(root),
        "temGit": tem_git,
    }


def _render_local_block(root, regras_extras=""):
    stack, valid, ignores = _detect_project_info(root)
    lines = [
        LOCAL_START,
        "## maestro-orchestra",
        "- **Tarefas médias ou grandes** (2+ arquivos, feature/tela, bug sem causa óbvia, testes, revisão): chame a skill `/orquestrador` e siga a configuração do usuário (`fluxo`, `lado`, modelo e esforço de cada agente — seja dividindo entre Claude e Gemini ou usando apenas agentes Claude).",
        "- **Economia de cota:** siga o `lado` e o `min_livre` da config; quando houver folga no Gemini, prefira delegar as etapas permitidas para poupar o Claude (`verifier` é sempre Claude). Mesmo quando ficar só no Claude, delegue aos agentes nativos (`haiku`/`sonnet`) só as etapas necessárias — evite fazer tudo no modelo principal.",
        "- **Tarefas pequenas** (pergunta rápida ou ajuste simples em 1 arquivo): faça direto, sem orquestrador.",
        "- **Depois de delegar ao Gemini:** confira o `git diff` antes de concluir; se atingir o limite de `falhas`, a tarefa volta ao Claude.",
        "- **Sessões:** não crie sessões filhas (\"nova sessão a partir desta\") sem pedido explícito do usuário — isso acorda sessões antigas em cascata e gasta muita cota.",
        f"- Stack detectada: {stack}",
        f"- Validação sugerida: {valid}",
    ]
    if ignores:
        lines.append(f"- Ignore: {ignores}")
    bloqueios = _project_agent_denies(root)
    if bloqueios:
        lines.append(f"- Atenção: `.claude/settings.local.json` bloqueia {', '.join(bloqueios)}")
    extras = [ln.strip() for ln in str(regras_extras or "").splitlines() if ln.strip()]
    if extras:
        lines.append("- Regras extras deste projeto:")
        for ex in extras:
            lines.append(f"  - {ex.lstrip('-* ').strip()}")
    lines.append(LOCAL_END)
    return "\n".join(lines) + "\n"


def sync_claude_local(folder, enabled, regras_extras=""):
    """Create/update or cleanly remove only the maestro-orchestra block in <folder>/CLAUDE.local.md."""
    root = Path(folder)
    if not root.is_dir():
        return
    path = root / "CLAUDE.local.md"
    old = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if enabled:
        block = _render_local_block(root, regras_extras=regras_extras)
        if LOCAL_START in old and LOCAL_END in old:
            new = LOCAL_BLOCK.sub(block, old, count=1)
        elif old.strip():
            new = old.rstrip() + "\n\n" + block
        else:
            new = block
        if new != old:
            path.write_text(new, encoding="utf-8")
    elif path.exists() and LOCAL_START in old and LOCAL_END in old:
        rest = LOCAL_BLOCK.sub("", old).strip()
        if rest:
            path.write_text(rest + "\n", encoding="utf-8")
        else:
            path.unlink()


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
    prev_projects = set(load().get("projetos", {}).keys())
    for path, (old, new) in files.items():
        path.with_suffix(".md.bak").write_text(old, encoding="utf-8")
        path.write_text(new, encoding="utf-8")
    temp = CONFIG.with_suffix(".tmp")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(CONFIG)
    cur_projects = config.get("projetos", {})
    for folder, project in cur_projects.items():
        try:
            sync_claude_local(folder, project.get("ligado", True), project.get("regras_extras", ""))
        except OSError:
            pass
    for removed in prev_projects - set(cur_projects.keys()):
        try:
            sync_claude_local(removed, False)
        except OSError:
            pass


def _same_or_inside(here, root):
    try:
        if here.is_relative_to(root):
            return True
    except ValueError:
        pass
    try:
        cur = here
        while True:
            if os.path.samefile(cur, root):
                return True
            if cur.parent == cur:
                break
            cur = cur.parent
    except OSError:
        pass
    return False


def effective(folder):
    """Global config with the overrides of the project that contains folder."""
    config = load()
    here = Path(folder or ".").resolve()
    matches = [p for p in config["projetos"] if _same_or_inside(here, Path(p).resolve())]
    project = config["projetos"][max(matches, key=len)] if matches else {}
    config["gemini"] = {**config["gemini"], **project.get("gemini", {})}
    config["ligado"] = bool(matches) and project.get("ligado", True)
    config["claude"] = {n: a["modelo"] for n, a in config["agentes"].items()} | project.get("claude", {})
    return config


def _read_claude_cache():
    try:
        data = json.loads(CLAUDE_QUOTA_CACHE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("ts", 0)) < CLAUDE_QUOTA_TTL and isinstance(data.get("grupo"), dict):
            return data["grupo"]
    except Exception:
        pass
    return None


def _write_claude_cache(grupo):
    try:
        CLAUDE_QUOTA_CACHE.write_text(json.dumps({"ts": time.time(), "grupo": grupo}), encoding="utf-8")
    except OSError:
        pass


def _norm_util(val):
    v = float(val or 0.0)
    return max(0.0, min(1.0, v / 100.0 if v > 1 else v))


def claude_oauth_group(body):
    """Parse Anthropic OAuth /api/oauth/usage response (5h, weekly, Opus weekly) with 0 tokens."""
    labels = (("five_hour", "5 horas"), ("seven_day", "Semanal"), ("seven_day_opus", "Opus semanal"))
    janelas = []
    for key, label in labels:
        obj = body.get(key)
        if isinstance(obj, dict) and obj.get("utilization") is not None:
            janelas.append({
                "janela": key,
                "rotulo": label,
                "usado": _norm_util(obj.get("utilization")),
                "redefine": _iso_time(obj.get("resets_at")),
            })
    if not janelas:
        raise ValueError("sem janelas OAuth")
    return {"id": "claude-code", "nome": "Claude Code", "cor": "claude", "janelas": janelas}


def _fetch_claude_oauth_group():
    cred_path = HOME / ".claude" / ".credentials.json"
    if not cred_path.exists():
        return None
    try:
        tok = json.loads(cred_path.read_text(encoding="utf-8")).get("claudeAiOauth", {}).get("accessToken")
        if not tok:
            return None
        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {tok}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-code/2.0",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return claude_oauth_group(json.loads(resp.read().decode("utf-8")))
    except Exception:
        return None


def measure_all(incluir_claude=True, usar_cache=True):
    """All quota groups (Claude via 0-token OAuth first, Haiku fallback with 3-min cache + live agy groups)."""
    grupos = []
    if incluir_claude:
        cached = _read_claude_cache() if usar_cache else None
        if cached is not None:
            grupos.append(cached)
        else:
            oauth_g = _fetch_claude_oauth_group()
            if oauth_g is not None:
                _write_claude_cache(oauth_g)
                grupos.append(oauth_g)
            else:
                # Fallback: Claude Code CLI (spends ~1k Haiku tokens; neutral cwd and no tools/settings keep it that small)
                try:
                    out = call(
                        ["claude", "-p", "OK", "--model", "haiku", "--output-format", "stream-json", "--verbose",
                         "--setting-sources", "", "--strict-mcp-config", "--tools", "", "--system-prompt", "Reply OK.",
                         "--no-session-persistence", "--disable-slash-commands"],
                        cwd=tempfile.gettempdir(), timeout=120).stdout
                    g = claude_group(out)
                    _write_claude_cache(g)
                    grupos.append(g)
                except Exception:
                    grupos.append({"id": "claude-code", "nome": "Claude Code", "cor": "claude", "janelas": None})

    # agy (free, returns Gemini Models, Claude and GPT models, and any future group)
    try:
        data = json.loads(call([str(AGY), "-p", "/usage", "--output-format", "json"], timeout=90).stdout)
        grupos.extend(agy_groups(data))
    except Exception:
        grupos.append({"id": "agy:erro", "nome": "agy (Gemini / outros)", "cor": "gemini", "janelas": None})

    return {"grupos": grupos}


def measure_detail(usar_cache=True):
    """Used fraction per side and window: {'gemini': {'5h': x, 'semanal': y}, 'claude': ...}."""
    detail = {"gemini": None, "claude": None}
    for g in measure_all(incluir_claude=True, usar_cache=usar_cache).get("grupos", []):
        if g.get("id") == "claude-code" and g.get("janelas"):
            detail["claude"] = {j["rotulo"].replace("5 horas", "5h").lower(): j["usado"] for j in g["janelas"]}
        elif g.get("id") == "agy:Gemini Models" and g.get("janelas"):
            detail["gemini"] = {j["rotulo"].replace("5 horas", "5h").lower(): j["usado"] for j in g["janelas"]}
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


def _log_history(folder, agent, model, dur_s, status, usage=None, task="", response=""):
    """Append one compact JSONL line to the global Gemini history file (never writes to project)."""
    try:
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        usage = usage or {}
        entry = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "projeto": str(Path(folder or ".").resolve()),
            "agente": agent,
            "lado": "gemini",
            "modelo": model,
            "duracao_s": round(dur_s, 1),
            "entrada": int(usage.get("input_tokens") or 0),
            "saida": int(usage.get("output_tokens") or 0),
            "status": status,
            "pedido": re.sub(r"\s+", " ", str(task)).strip()[:240],
            "resposta": re.sub(r"\s+", " ", str(response)).strip()[:360],
        }
        with HISTORY.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _mark_active(folder, agent, model, task):
    """Registra agente Gemini em execução (somente informativo, nunca quebra o run)."""
    run_id = f"g-{os.getpid()}-{int(time.time() * 1000)}"
    try:
        ACTIVE.parent.mkdir(parents=True, exist_ok=True)
        items = json.loads(ACTIVE.read_text(encoding="utf-8", errors="replace")) if ACTIVE.exists() else {}
        if not isinstance(items, dict):
            items = {}
        items[run_id] = {
            "id": run_id,
            "pid": os.getpid(),
            "side": "gemini",
            "projeto": str(Path(folder or ".").resolve()),
            "agent": agent,
            "model": model,
            "ask": re.sub(r"\s+", " ", str(task)).strip()[:180],
            "inicio": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        tmp = ACTIVE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(ACTIVE)
    except (OSError, ValueError):
        pass
    return run_id


def _unmark_active(run_id):
    try:
        if not ACTIVE.exists():
            return
        items = json.loads(ACTIVE.read_text(encoding="utf-8", errors="replace"))
        if isinstance(items, dict) and run_id in items:
            items.pop(run_id, None)
            tmp = ACTIVE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(ACTIVE)
    except (OSError, ValueError):
        pass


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
    t0 = time.monotonic()
    run_id = _mark_active(folder, agent, model, task)
    try:
        done = call(cmd, cwd=folder)
        data = json.loads(done.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as error:
        _log_history(folder, agent, model, time.monotonic() - t0, "erro", task=task, response=type(error).__name__)
        sys.exit(f"ERRO: agy falhou ({type(error).__name__})")
    finally:
        _unmark_active(run_id)
    if data.get("status") != "SUCCESS" or not data.get("response", "").strip():
        err_msg = data.get("error") or done.stderr[-500:]
        _log_history(folder, agent, model, time.monotonic() - t0, "erro", usage=data.get("usage"), task=task, response=err_msg)
        sys.exit(f"ERRO: agy {data.get('status')}: {err_msg}")
    usage = data.get("usage", {})
    resp = data["response"].strip()
    _log_history(folder, agent, model, time.monotonic() - t0, "ok", usage=usage, task=task, response=resp)
    print(resp)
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
    og = claude_oauth_group({"five_hour": {"utilization": 22.0, "resets_at": "2026-12-20T16:00:00Z"},
                             "seven_day": {"utilization": 97.0, "resets_at": "2026-12-20T16:00:00Z"},
                             "seven_day_opus": {"utilization": 45.0, "resets_at": "2026-12-20T16:00:00Z"}})
    assert len(og["janelas"]) == 3 and round(og["janelas"][2]["usado"], 2) == 0.45 and og["janelas"][2]["rotulo"] == "Opus semanal"
    with tempfile.TemporaryDirectory() as tmp:
        global CONFIG, AGENTS, CLAUDE_QUOTA_CACHE
        real, CONFIG, AGENTS, CLAUDE_QUOTA_CACHE = (CONFIG, AGENTS, CLAUDE_QUOTA_CACHE), Path(tmp, "c.json"), Path(tmp), Path(tmp, "qc.json")
        sample_g = {"id": "claude-code", "nome": "Claude Code", "cor": "claude", "janelas": []}
        _write_claude_cache(sample_g)
        assert _read_claude_cache() == sample_g
        Path(tmp, "qc.json").write_text(json.dumps({"ts": time.time() - CLAUDE_QUOTA_TTL - 10, "grupo": sample_g}), encoding="utf-8")
        assert _read_claude_cache() is None
        Path(tmp, "explorer.md").write_text("---\nname: explorer\nmodel: haiku\n---\n\nOi.\n", encoding="utf-8")
        config = load()
        config["agentes"]["explorer"]["modelo"] = "sonnet"
        config["projetos"] = {tmp: {"claude": {"explorer": "opus"}}}
        save(config)
        assert "model: sonnet" in Path(tmp, "explorer.md").read_text(encoding="utf-8")
        assert effective(tmp)["claude"]["explorer"] == "opus"
        assert effective(tmp)["ligado"] is True
        assert effective(Path(tmp).parent)["ligado"] is False
        # CLAUDE.local.md sync test (preserve user notes, then remove block on disable/remove)
        local_md = Path(tmp, "CLAUDE.local.md")
        assert local_md.exists() and LOCAL_START in local_md.read_text(encoding="utf-8")
        local_md.write_text("Nota do usuario.\n\n" + local_md.read_text(encoding="utf-8"), encoding="utf-8")
        config["projetos"][tmp]["ligado"] = False
        save(config)
        assert "Nota do usuario." in local_md.read_text(encoding="utf-8")
        assert LOCAL_START not in local_md.read_text(encoding="utf-8")
        config["projetos"][tmp]["ligado"] = True
        config["projetos"][tmp]["regras_extras"] = "Sem Co-Authored-By"
        (Path(tmp) / ".claude").mkdir(exist_ok=True)
        (Path(tmp) / ".claude" / "settings.local.json").write_text(
            json.dumps({"permissions": {"deny": ["Agent(explorer)"]}}), encoding="utf-8")
        save(config)
        txt = local_md.read_text(encoding="utf-8")
        assert "Nota do usuario." in txt and LOCAL_START in txt
        assert "Sem Co-Authored-By" in txt and "Agent(explorer)" in txt
        st_info = claude_local_status(tmp)
        assert st_info["existe"] is True and st_info["ignorado"] is False
        assert "Agent(explorer)" in st_info["bloqueios"]
        (Path(tmp) / ".gitignore").write_text("CLAUDE.local.md\n", encoding="utf-8")
        assert claude_local_status(tmp)["ignorado"] is True
        local_md.unlink()
        config["projetos"] = {}
        save(config)
        assert not local_md.exists()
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
        CONFIG, AGENTS, CLAUDE_QUOTA_CACHE = real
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
