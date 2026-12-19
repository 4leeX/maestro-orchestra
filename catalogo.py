"""catalogo.py — lista e gerencia skills, agentes e plugins globais e locais por projeto (std lib)."""
import json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
import orq

FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
HEAVY_TOKENS = 3500
SKIP_DIRS = {".trash", ".disabled", "synced", ".system", "__pycache__"}


def _home():
    return Path(os.environ.get("ORQ_HOME") or Path.home())


def _providers():
    h = _home()
    return [
        {
            "id": "claude",
            "nome": "Claude Code",
            "skills": h / ".claude" / "skills",
            "builtin_skills": None,
            "settings": h / ".claude" / "settings.json",
            "installed_plugins": h / ".claude" / "plugins" / "installed_plugins.json",
        },
        {
            "id": "antigravity",
            "nome": "Antigravity / Gemini",
            "skills": h / ".gemini" / "antigravity" / "skills",
            "builtin_skills": h / ".gemini" / "antigravity" / "builtin" / "skills",
            "settings": None,
            "installed_plugins": None,
        },
        {
            "id": "codex",
            "nome": "Codex",
            "skills": h / ".codex" / "skills",
            "builtin_skills": h / ".codex" / "skills" / ".system",
            "settings": None,
            "installed_plugins": None,
        },
    ]


def _project_providers(root):
    return [
        {
            "id": "claude",
            "nome": "Claude Code",
            "skills": root / ".claude" / "skills",
            "agents": root / ".claude" / "agents",
            "settings_local": root / ".claude" / "settings.local.json",
            "settings": root / ".claude" / "settings.json",
        },
        {
            "id": "antigravity",
            "nome": "Antigravity / Gemini",
            "skills": root / ".gemini" / "skills",
            "agents": None,
            "settings_local": None,
            "settings": None,
        },
        {
            "id": "codex",
            "nome": "Codex",
            "skills": root / ".codex" / "skills",
            "agents": None,
            "settings_local": None,
            "settings": None,
        },
    ]


def _prov_map(folder=None):
    if folder:
        root = _check_registered_project(folder)
        return {p["id"]: p for p in _project_providers(root)}
    return {p["id"]: p for p in _providers()}


def _check_registered_project(folder):
    if not folder:
        raise ValueError("pasta do projeto não informada")
    cfg = orq.load()
    target = Path(folder).resolve()
    for reg in cfg.get("projetos", {}):
        if Path(reg).resolve() == target:
            if not target.is_dir():
                raise ValueError(f"pasta não existe: {folder}")
            return target
    raise ValueError("projeto não está cadastrado na aba Projetos")


def _parse_front(text):
    m = FRONT.match(text)
    if not m:
        return {}, text
    head = m.group(1)
    fields = {}
    for line in head.splitlines():
        km = re.match(r"^([a-zA-Z0-9_-]+):\s*(.*)$", line)
        if km:
            val = km.group(2).strip().strip('"').strip("'")
            fields[km.group(1).lower()] = val
    return fields, text[m.end():]


def _skill_entry(prov_id, folder, active=True, native=False, trash=False, scope="global"):
    skill_md = folder / "SKILL.md"
    raw_name = folder.name
    display_name = raw_name.split("__", 1)[0] if (trash and "__" in raw_name) else raw_name
    desc, content = "", ""
    size_kb, tokens, heavy = None, None, False
    if skill_md.exists():
        content = skill_md.read_text(encoding="utf-8", errors="replace")
        fields, _ = _parse_front(content)
        desc = fields.get("description", "")
        if not desc:
            for ln in content.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("---") and not ln.startswith("#"):
                    desc = ln[:180]
                    break
        size_kb = round(len(content.encode("utf-8")) / 1024, 1)
        tokens = max(1, round(len(content) / 4))
        heavy = tokens >= HEAVY_TOKENS
    else:
        desc = "Pasta de skill sem arquivo SKILL.md."

    state = "trash" if trash else ("native" if native else ("active" if active else "inactive"))
    return {
        "id": f"{scope}:{prov_id}:skill:{state}:{raw_name}",
        "provider": prov_id,
        "kind": "skill",
        "name": display_name,
        "folderName": raw_name,
        "desc": desc,
        "sizeKb": size_kb,
        "tokens": tokens,
        "heavy": heavy,
        "path": str(folder),
        "active": active and not trash,
        "native": native,
        "trash": trash,
        "content": content,
        "version": None,
        "installed": None,
    }


def _agent_entry(prov_id, md_path, active=True, trash=False):
    raw_name = md_path.stem
    display_name = raw_name.split("__", 1)[0] if (trash and "__" in raw_name) else raw_name
    content = md_path.read_text(encoding="utf-8", errors="replace")
    fields, _ = _parse_front(content)
    desc = fields.get("description", "")
    if not desc:
        for ln in content.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("---") and not ln.startswith("#"):
                desc = ln[:180]
                break
    size_kb = round(len(content.encode("utf-8")) / 1024, 1)
    tokens = max(1, round(len(content) / 4))
    state = "trash" if trash else ("active" if active else "inactive")
    return {
        "id": f"local:{prov_id}:agente:{state}:{raw_name}",
        "provider": prov_id,
        "kind": "agente",
        "name": display_name,
        "folderName": md_path.name,
        "desc": desc or f"Agente local ({fields.get('model', 'inherit')}).",
        "sizeKb": size_kb,
        "tokens": tokens,
        "heavy": tokens >= HEAVY_TOKENS,
        "path": str(md_path),
        "active": active and not trash,
        "native": False,
        "trash": trash,
        "content": content,
        "version": fields.get("model") or None,
        "installed": None,
    }


def _scan_skills_dir(prov_id, base, active=True, native=False, trash=False, skip_system=True, scope="global"):
    items = []
    if not base or not base.is_dir():
        return items
    for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir():
            continue
        if skip_system and child.name in SKIP_DIRS:
            continue
        items.append(_skill_entry(prov_id, child, active=active, native=native, trash=trash, scope=scope))
    return items


def _scan_agents_dir(prov_id, base, active=True, trash=False):
    items = []
    if not base or not base.is_dir():
        return items
    for child in sorted(base.glob("*.md"), key=lambda p: p.name.lower()):
        if child.name.endswith(".bak") or child.name.endswith(".tmp"):
            continue
        items.append(_agent_entry(prov_id, child, active=active, trash=trash))
    return items


def _read_json(path):
    if not path or not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def _write_json_bak(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.with_suffix(path.suffix + ".bak").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def list_all():
    items = []
    provs = _providers()
    for p in provs:
        pid = p["id"]
        items.extend(_scan_skills_dir(pid, p["skills"], active=True, native=False, trash=False, scope="global"))
        if p["skills"]:
            items.extend(_scan_skills_dir(pid, p["skills"] / ".disabled", active=False, native=False, trash=False, skip_system=False, scope="global"))
            items.extend(_scan_skills_dir(pid, p["skills"] / ".trash", active=False, native=False, trash=True, skip_system=False, scope="global"))
        if p["builtin_skills"] and p["builtin_skills"].is_dir():
            if pid == "codex":
                items.append(_skill_entry(pid, p["builtin_skills"], active=True, native=True, trash=False, scope="global"))
            else:
                items.extend(_scan_skills_dir(pid, p["builtin_skills"], active=True, native=True, trash=False, skip_system=False, scope="global"))
        if p["installed_plugins"] and p["installed_plugins"].exists():
            inst = _read_json(p["installed_plugins"]).get("plugins", {})
            settings = _read_json(p["settings"])
            enabled = settings.get("enabledPlugins", {})
            for key, entries in sorted(inst.items()):
                info = entries[0] if isinstance(entries, list) and entries else {}
                raw_date = str(info.get("installedAt", ""))[:10]
                date_br = f"{raw_date[8:10]}/{raw_date[5:7]}/{raw_date[0:4]}" if re.match(r"\d{4}-\d{2}-\d{2}", raw_date) else raw_date
                is_on = bool(enabled.get(key, True))
                items.append({
                    "id": f"global:{pid}:plugin:installed:{key}",
                    "provider": pid,
                    "kind": "plugin",
                    "name": key,
                    "folderName": key,
                    "desc": f"Plugin instalado globalmente no {p['nome']} (escopo {info.get('scope', 'user')}).",
                    "sizeKb": None,
                    "tokens": None,
                    "heavy": False,
                    "path": str(info.get("installPath", "")),
                    "active": is_on,
                    "native": False,
                    "trash": False,
                    "content": None,
                    "version": info.get("version"),
                    "installed": date_br or None,
                })
    return {
        "itens": items,
        "provedores": [{"id": p["id"], "nome": p["nome"]} for p in provs],
    }


def list_project(folder):
    """Read-only scan of local agents/skills/plugins for a registered project + compact global summary."""
    root = _check_registered_project(folder)
    provs = _project_providers(root)
    locais = []
    bloqueios = []

    for p in provs:
        pid = p["id"]
        # Local skills
        locais.extend(_scan_skills_dir(pid, p["skills"], active=True, native=False, trash=False, scope="local"))
        if p["skills"]:
            locais.extend(_scan_skills_dir(pid, p["skills"] / ".disabled", active=False, native=False, trash=False, skip_system=False, scope="local"))
            locais.extend(_scan_skills_dir(pid, p["skills"] / ".trash", active=False, native=False, trash=True, skip_system=False, scope="local"))
        # Local agents
        if p["agents"]:
            locais.extend(_scan_agents_dir(pid, p["agents"], active=True, trash=False))
            locais.extend(_scan_agents_dir(pid, p["agents"] / ".disabled", active=False, trash=False))
            locais.extend(_scan_agents_dir(pid, p["agents"] / ".trash", active=False, trash=True))
        # Local plugin overrides (enabledPlugins in settings.local.json or settings.json)
        if pid == "claude":
            sl = _read_json(p["settings_local"])
            ss = _read_json(p["settings"])
            local_enabled = {**ss.get("enabledPlugins", {}), **sl.get("enabledPlugins", {})}
            for key, is_on in sorted(local_enabled.items()):
                locais.append({
                    "id": f"local:claude:plugin:override:{key}",
                    "provider": "claude",
                    "kind": "plugin",
                    "name": key,
                    "folderName": key,
                    "desc": "Override local em .claude/settings.local.json (vale apenas neste projeto).",
                    "sizeKb": None,
                    "tokens": None,
                    "heavy": False,
                    "path": str(p["settings_local"]),
                    "active": bool(is_on),
                    "native": False,
                    "trash": False,
                    "content": None,
                    "version": None,
                    "installed": None,
                })
            # Check permission denies mentioning agents
            for rule in sl.get("permissions", {}).get("deny", []):
                if "Agent(" in str(rule):
                    bloqueios.append(str(rule))

    # Global read-only summary used by this project
    cfg = orq.load()
    eff = orq.effective(str(root))
    proj_cfg = next((v for k, v in cfg.get("projetos", {}).items() if Path(k).resolve() == root), {})
    overrides = []
    for k, v in proj_cfg.get("claude", {}).items():
        overrides.append(f"{k} → {v}")
    for k, v in proj_cfg.get("gemini", {}).items():
        overrides.append(f"{k} → {v}")
    override_nota = ("override: " + ", ".join(overrides)) if overrides else "segue config global"

    globais_itens = []
    for name, ag in cfg.get("agentes", {}).items():
        modelo_eff = eff.get("claude", {}).get(name, ag.get("modelo"))
        globais_itens.append({
            "kind": "agente",
            "provider": "claude",
            "name": name,
            "desc": (ag.get("instrucoes", "").splitlines() or [""])[0][:160],
            "tokens": max(1, round(len(ag.get("instrucoes", "")) / 4)),
            "label": f"{name} ({modelo_eff})" if name in proj_cfg.get("claude", {}) else name,
        })
    for it in list_all()["itens"]:
        if not it["native"] and not it["trash"] and it["active"]:
            globais_itens.append({
                "kind": it["kind"],
                "provider": it["provider"],
                "name": it["name"],
                "desc": it["desc"],
                "tokens": it["tokens"],
                "label": f"{it['kind']}: {it['name']}",
            })

    return {
        "pasta": str(root),
        "nome": root.name,
        "locais": locais,
        "globais": globais_itens,
        "overrideNota": override_nota,
        "bloqueios": bloqueios,
        "provedores": [{"id": p["id"], "nome": p["nome"]} for p in provs],
    }


def _find(item_id, folder=None):
    items = list_project(folder)["locais"] if folder else list_all()["itens"]
    for it in items:
        if it["id"] == item_id:
            return it
    raise ValueError("item não encontrado")


def _safe_child(parent, name):
    target = (parent / name).resolve()
    parent_res = parent.resolve()
    if target.parent != parent_res:
        raise ValueError("caminho inválido")
    return target


def _ensure_not_native(it):
    if it["native"]:
        raise ValueError("recurso nativo é somente leitura")


def save_skill(item_id, content, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["kind"] not in ("skill", "agente") or it["trash"]:
        raise ValueError("não é possível editar este item")
    path = (Path(it["path"]) / "SKILL.md") if it["kind"] == "skill" else Path(it["path"])
    if path.exists():
        path.with_suffix(".md.bak").write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    return {"ok": True}


def toggle_item(item_id, active, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["trash"]:
        raise ValueError("restaure da lixeira antes de ativar/desativar")
    prov = _prov_map(folder)[it["provider"]]
    active = bool(active)

    if it["kind"] == "plugin":
        settings_path = prov["settings_local"] if folder else prov["settings"]
        if not settings_path:
            raise ValueError("provedor sem settings.json de plugins")
        settings = _read_json(settings_path)
        settings.setdefault("enabledPlugins", {})[it["name"]] = active
        _write_json_bak(settings_path, settings)
        return {"ok": True}

    root = prov["agents"] if it["kind"] == "agente" else prov["skills"]
    disabled_root = root / ".disabled"
    src = Path(it["path"])
    if active and not it["active"]:
        dst = _safe_child(root, src.name)
        if dst.exists():
            raise ValueError(f"já existe um item ativo chamado '{src.name}'")
        shutil.move(str(src), str(dst))
    elif not active and it["active"]:
        disabled_root.mkdir(parents=True, exist_ok=True)
        dst = _safe_child(disabled_root, src.name)
        if dst.exists():
            raise ValueError(f"já existe um item desativado chamado '{src.name}'")
        shutil.move(str(src), str(dst))
    return {"ok": True}


def trash_item(item_id, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["kind"] == "plugin":
        raise ValueError("plugins não vão para a lixeira; use Desativar")
    if it["trash"]:
        return {"ok": True}
    prov = _prov_map(folder)[it["provider"]]
    root = prov["agents"] if it["kind"] == "agente" else prov["skills"]
    trash_root = root / ".trash"
    trash_root.mkdir(parents=True, exist_ok=True)
    src = Path(it["path"])
    dst = _safe_child(trash_root, src.name)
    if dst.exists():
        if it["kind"] == "agente":
            dst = _safe_child(trash_root, f"{src.stem}__{int(time.time())}.md")
        else:
            dst = _safe_child(trash_root, f"{src.name}__{int(time.time())}")
    shutil.move(str(src), str(dst))
    return {"ok": True}


def restore_item(item_id, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["kind"] == "plugin" or not it["trash"]:
        raise ValueError("item não está na lixeira")
    prov = _prov_map(folder)[it["provider"]]
    root = prov["agents"] if it["kind"] == "agente" else prov["skills"]
    src = Path(it["path"])
    if it["kind"] == "agente":
        clean_name = src.stem.split("__", 1)[0] + ".md"
    else:
        clean_name = src.name.split("__", 1)[0]
    dst = _safe_child(root, clean_name)
    if dst.exists():
        raise ValueError(f"já existe um item chamado '{clean_name}'")
    root.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"ok": True}


def delete_permanent(item_id, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["kind"] == "plugin" or not it["trash"]:
        raise ValueError("só é permitido excluir definitivamente itens que já estão na lixeira")
    prov = _prov_map(folder)[it["provider"]]
    root = prov["agents"] if it["kind"] == "agente" else prov["skills"]
    trash_root = (root / ".trash").resolve()
    target = Path(it["path"]).resolve()
    if target.parent != trash_root:
        raise ValueError("caminho fora da lixeira")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"ok": True}


def copy_skill(item_id, target_provider, folder=None):
    it = _find(item_id, folder)
    _ensure_not_native(it)
    if it["kind"] != "skill" or it["trash"]:
        raise ValueError("só skills ativas/desativadas podem ser copiadas")
    provs = _prov_map(folder)
    if target_provider not in provs:
        raise ValueError("IA de destino inválida")
    if target_provider == it["provider"]:
        raise ValueError("escolha uma IA diferente da origem")
    dst_root = provs[target_provider]["skills"]
    dst_root.mkdir(parents=True, exist_ok=True)
    src = Path(it["path"])
    dst = _safe_child(dst_root, src.name)
    if dst.exists():
        raise ValueError(f"já existe '{src.name}' em {provs[target_provider]['nome']}")
    shutil.copytree(src, dst)
    return {"ok": True}


def open_folder(item_id, folder=None):
    it = _find(item_id, folder)
    target = Path(it["path"])
    if target.is_file():
        target = target.parent
    if not target.exists():
        raise ValueError("pasta não encontrada no disco")
    if sys.platform == "win32":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return {"ok": True}


def set_analysis_model(model):
    model = str(model or "").strip()
    if not orq.GEMINI.fullmatch(model):
        raise ValueError(f"modelo Gemini inválido para análise: {model}")
    cfg = orq.load()
    cfg["analise_modelo"] = model
    orq.save(cfg)
    return {"ok": True, "modelo": model}


def analyze_project(folder, run_ai=True):
    """Read-only conflict/overlap analysis: instant Python checks + optional Gemini semantic check."""
    data = list_project(folder)
    locais_ativos = [i for i in data["locais"] if not i["trash"] and i["active"]]
    globais = data["globais"]

    # 1. Exact name conflicts (local vs global)
    conflitos = []
    global_keys = {(g["kind"], g["name"].lower()): g for g in globais}
    for loc in locais_ativos:
        key = (loc["kind"], loc["name"].lower())
        if key in global_keys:
            conflitos.append(f"{loc['kind']} '{loc['name']}' local tem o mesmo nome de um item global.")

    # 2. Heavy items
    pesadas = []
    for loc in locais_ativos:
        if loc.get("heavy"):
            pesadas.append(f"{loc['kind']} '{loc['name']}' (local): ~{loc['tokens']} tokens")
    for g in globais:
        tok = g.get("tokens") or 0
        if tok >= HEAVY_TOKENS:
            pesadas.append(f"{g['kind']} '{g['name']}' (global): ~{tok} tokens")

    # 3. Semantic check via Gemini (agy)
    cfg = orq.load()
    modelo = cfg.get("analise_modelo") or cfg.get("gemini", {}).get("explorer") or "gemini-4-hydrogen-low"
    if not orq.GEMINI.fullmatch(modelo):
        modelo = "gemini-4-hydrogen-low"

    ia_texto = None
    erro_ia = None
    if run_ai:
        resumo = {
            "projeto": data["nome"],
            "globais": [{"tipo": g["kind"], "provedor": g["provider"], "nome": g["name"], "desc": g.get("desc", ""), "tokens": g.get("tokens")} for g in globais],
            "locais": [{"tipo": l["kind"], "provedor": l["provider"], "nome": l["name"], "desc": l.get("desc", ""), "tokens": l.get("tokens")} for l in locais_ativos],
        }
        prompt = (
            "Você é um revisor técnico. Analise em português, de forma curta e objetiva, "
            "os agentes, skills e plugins GLOBAIS e LOCAIS usados por este projeto.\n"
            "Procure por:\n"
            "1. Sobreposição de função (local duplicando global ou outro local).\n"
            "2. O que vale manter, unificar ou desativar.\n"
            "3. Riscos de excesso de contexto (itens pesados).\n"
            "Não altere nenhum arquivo; apenas responda em tópicos curtos.\n\n"
            f"Dados:\n{json.dumps(resumo, ensure_ascii=False, indent=2)}"
        )
        try:
            done = orq.call([str(orq.AGY), "--model", modelo, "--output-format", "json", "-p", prompt], timeout=120)
            parsed = json.loads(done.stdout)
            if parsed.get("status") == "SUCCESS" and parsed.get("response", "").strip():
                ia_texto = parsed["response"].strip()
            else:
                erro_ia = parsed.get("error") or done.stderr[-300:] or "resposta vazia do agy"
        except Exception as err:
            erro_ia = f"agy falhou ({type(err).__name__})"

    return {
        "projeto": data["nome"],
        "modelo": modelo,
        "conflitos": conflitos,
        "pesadas": pesadas,
        "bloqueios": data["bloqueios"],
        "ia": ia_texto,
        "erroIa": erro_ia,
    }


def test():
    with tempfile.TemporaryDirectory() as tmp:
        old = os.environ.get("ORQ_HOME")
        os.environ["ORQ_HOME"] = tmp
        real_orq = (orq.CONFIG, orq.AGENTS)
        try:
            h = Path(tmp)
            orq.CONFIG = h / ".claude" / "orquestrador.json"
            orq.AGENTS = h / ".claude" / "agents"
            orq.AGENTS.mkdir(parents=True)
            (orq.AGENTS / "explorer.md").write_text("---\nname: explorer\nmodel: haiku\n---\n\nLe codigo.\n", encoding="utf-8")

            # Global Claude skill, plugin, Antigravity builtin skill
            sk = h / ".claude" / "skills" / "demo"
            sk.mkdir(parents=True)
            (sk / "SKILL.md").write_text("---\nname: demo\ndescription: Skill de teste\n---\n\nOla.\n", encoding="utf-8")
            builtin = h / ".gemini" / "antigravity" / "builtin" / "skills" / "nativa"
            builtin.mkdir(parents=True)
            (builtin / "SKILL.md").write_text("---\nname: nativa\ndescription: Nativa\n---\n\nFixa.\n", encoding="utf-8")
            st = h / ".claude" / "settings.json"
            st.write_text(json.dumps({"enabledPlugins": {"p@x": True}}), encoding="utf-8")
            ip = h / ".claude" / "plugins" / "installed_plugins.json"
            ip.parent.mkdir(parents=True, exist_ok=True)
            ip.write_text(json.dumps({"version": 2, "plugins": {"p@x": [{"version": "1.0.0", "scope": "user", "installedAt": "2026-12-01T00:00:00Z", "installPath": str(h)}]}}), encoding="utf-8")

            # Register a project
            proj = h / "meu-proj"
            proj.mkdir()
            (proj / ".claude" / "skills" / "demo").mkdir(parents=True)
            (proj / ".claude" / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: Sobrepoe global\n---\n\n" + ("x" * 16000), encoding="utf-8")
            (proj / ".claude" / "agents").mkdir(parents=True)
            (proj / ".claude" / "agents" / "helper.md").write_text("---\nname: helper\nmodel: sonnet\n---\n\nAjuda.\n", encoding="utf-8")

            cfg = orq.load()
            cfg["projetos"] = {str(proj): {"ligado": True, "claude": {"explorer": "opus"}}}
            orq.save(cfg)

            # Reject unregistered project
            try:
                list_project(str(h / "nao-existe"))
                raise AssertionError("aceitou projeto nao cadastrado")
            except ValueError:
                pass

            # Global tests
            items = list_all()["itens"]
            by_name = {i["name"]: i for i in items}
            assert by_name["nativa"]["native"] is True
            try:
                trash_item(by_name["nativa"]["id"])
                raise AssertionError("permitiu apagar nativa")
            except ValueError:
                pass

            # Project list + conflict + heavy check (without calling real agy)
            pdata = list_project(str(proj))
            assert "explorer → opus" in pdata["overrideNota"]
            assert any(i["name"] == "helper" and i["kind"] == "agente" for i in pdata["locais"])
            ana = analyze_project(str(proj), run_ai=False)
            assert len(ana["conflitos"]) == 1 and "demo" in ana["conflitos"][0]
            assert any("demo" in p for p in ana["pesadas"])

            # Local agent edit, disable, trash, restore, delete
            helper = next(i for i in pdata["locais"] if i["name"] == "helper")
            save_skill(helper["id"], "---\nname: helper\nmodel: haiku\n---\n\nNovo.\n", folder=str(proj))
            toggle_item(helper["id"], False, folder=str(proj))
            h_off = next(i for i in list_project(str(proj))["locais"] if i["name"] == "helper")
            assert h_off["active"] is False
            trash_item(h_off["id"], folder=str(proj))
            h_tr = next(i for i in list_project(str(proj))["locais"] if i["name"] == "helper")
            assert h_tr["trash"] is True
            restore_item(h_tr["id"], folder=str(proj))
            h_re = next(i for i in list_project(str(proj))["locais"] if i["name"] == "helper")
            trash_item(h_re["id"], folder=str(proj))
            h_tr2 = next(i for i in list_project(str(proj))["locais"] if i["name"] == "helper")
            delete_permanent(h_tr2["id"], folder=str(proj))
            assert not any(i["name"] == "helper" for i in list_project(str(proj))["locais"])

            # Analysis model validation
            assert set_analysis_model("gemini-4-carbon-medium")["modelo"] == "gemini-4-carbon-medium"
            try:
                set_analysis_model("claude-opus-5-5-low")
                raise AssertionError("aceitou Claude na analise")
            except ValueError:
                pass

            print("ok")
        finally:
            orq.CONFIG, orq.AGENTS = real_orq
            if old is None:
                os.environ.pop("ORQ_HOME", None)
            else:
                os.environ["ORQ_HOME"] = old


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        test()
    else:
        print(json.dumps(list_all(), ensure_ascii=False, indent=2))
