"""sessoes.py — gerencia sessões do Claude Code e do Antigravity (alertas, lixeira, handoff mínimo e auto-handoff)."""
import json, os, re, shutil, subprocess, sys, tempfile, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path
import orq

DEFAULT_CONFIG = {
    "janela_contexto_tokens": 400000,
    "alerta_amarelo_tokens": 240000,
    "alerta_vermelho_tokens": 340000,
    "auto_handoff_ativo": False,
    "auto_handoff_limite_tokens": 340000,
    "auto_handoff_destino": "claude",  # "claude" | "antigravity" | "perguntar"
    "handoff_max_chars": 2000,
    "handoff_modelo": "gemini-4-hydrogen-low",
    "intervalo_checagem_s": 15,
}
DESTINOS = ("claude", "antigravity", "perguntar")
SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def _home():
    return Path(os.environ.get("ORQ_HOME") or Path.home())


def _claude_projects_dir():
    return _home() / ".claude" / "projects"


def _trash_dir():
    return _home() / ".claude" / "sessions-trash"


def _state_file():
    return _home() / ".claude" / "sessions-state.json"


def _parse_ts(val):
    if not val:
        return None
    try:
        s = str(val).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _check_id(sid):
    sid = str(sid or "").strip()
    if not sid or not SAFE_ID.fullmatch(sid) or ".." in sid:
        raise ValueError(f"ID de sessão inválido: {sid!r}")
    return sid


def _load_state():
    sf = _state_file()
    if not sf.exists():
        return {"disparadas": {}, "pendentes": []}
    try:
        data = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
        data.setdefault("disparadas", {})
        data.setdefault("pendentes", [])
        return data
    except ValueError:
        return {"disparadas": {}, "pendentes": []}


def _save_state(state):
    sf = _state_file()
    sf.parent.mkdir(parents=True, exist_ok=True)
    tmp = sf.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(sf)


def get_config():
    cfg = orq.load()
    raw = cfg.get("sessoes") or {}
    merged = dict(DEFAULT_CONFIG)
    for k in DEFAULT_CONFIG:
        if k in raw and raw[k] is not None:
            merged[k] = raw[k]
    return merged


def save_config(data):
    janela = int(data.get("janela_contexto_tokens", DEFAULT_CONFIG["janela_contexto_tokens"]))
    amarelo = int(data.get("alerta_amarelo_tokens", DEFAULT_CONFIG["alerta_amarelo_tokens"]))
    vermelho = int(data.get("alerta_vermelho_tokens", DEFAULT_CONFIG["alerta_vermelho_tokens"]))
    auto_lim = int(data.get("auto_handoff_limite_tokens", DEFAULT_CONFIG["auto_handoff_limite_tokens"]))
    max_chars = int(data.get("handoff_max_chars", DEFAULT_CONFIG["handoff_max_chars"]))
    intervalo = int(data.get("intervalo_checagem_s", DEFAULT_CONFIG["intervalo_checagem_s"]))
    destino = str(data.get("auto_handoff_destino", DEFAULT_CONFIG["auto_handoff_destino"]))
    modelo = str(data.get("handoff_modelo", DEFAULT_CONFIG["handoff_modelo"])).strip()
    auto_on = bool(data.get("auto_handoff_ativo", False))

    orq.check(janela >= 10000, "janela de contexto deve ser >= 10000")
    orq.check(amarelo > 0 and vermelho >= amarelo, "alerta vermelho deve ser >= alerta amarelo (> 0)")
    orq.check(auto_lim > 0, "limite de auto-handoff deve ser > 0")
    orq.check(200 <= max_chars <= 12000, "handoff_max_chars deve ficar entre 200 e 12000")
    orq.check(5 <= intervalo <= 300, "intervalo_checagem_s deve ficar entre 5 e 300")
    orq.check(destino in DESTINOS, f"destino inválido: {destino}")
    orq.check(bool(orq.GEMINI.fullmatch(modelo)), f"modelo Gemini inválido: {modelo}")

    cfg = orq.load()
    cfg["sessoes"] = {
        "janela_contexto_tokens": janela,
        "alerta_amarelo_tokens": amarelo,
        "alerta_vermelho_tokens": vermelho,
        "auto_handoff_ativo": auto_on,
        "auto_handoff_limite_tokens": auto_lim,
        "auto_handoff_destino": destino,
        "handoff_max_chars": max_chars,
        "handoff_modelo": modelo,
        "intervalo_checagem_s": intervalo,
    }
    orq.save(cfg)
    return {"ok": True, "config": cfg["sessoes"]}


def _text_from_content(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                t = str(item.get("text") or "").strip()
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def _level(tokens, cfg):
    if tokens >= cfg["alerta_vermelho_tokens"]:
        return "bad"
    if tokens >= cfg["alerta_amarelo_tokens"]:
        return "warn"
    return "ok"


def _ctx_from_usage(u):
    """Contexto real da janela no turno = input + cache_read + cache_creation."""
    return (
        int(u.get("input_tokens") or 0)
        + int(u.get("cache_read_input_tokens") or 0)
        + int(u.get("cache_creation_input_tokens") or 0)
    )


def _scan_subagents(session_jsonl, cfg, depth=0):
    """Retorna (quantidade_total, tokens_acumulados, lista_de_subsessoes) recursivamente."""
    if depth > 4:
        return 0, 0, []
    sub_dir = session_jsonl.with_suffix("") / "subagents"
    if not sub_dir.is_dir():
        return 0, 0, []
    janela = max(1, int(cfg.get("janela_contexto_tokens") or 400000))
    count = 0
    total_tokens = 0
    subs = []
    for p in sorted(sub_dir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True):
        count += 1
        meta_path = p.with_suffix(".meta.json")
        meta = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
            except (ValueError, OSError):
                meta = {}
        seen = set()
        in_tok = out_tok = cache_tok = 0
        last_ctx = 0
        last_dt = None
        titulo = str(meta.get("description") or "").strip()
        agente = str(meta.get("agentType") or meta.get("subagentType") or "").strip()
        modelo = str(meta.get("model") or "").strip()
        try:
            st = p.stat()
            size_kb = round(st.st_size / 1024, 1)
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    try:
                        obj = json.loads(ln)
                    except ValueError:
                        continue
                    dt = _parse_ts(obj.get("timestamp"))
                    if dt and (last_dt is None or dt > last_dt):
                        last_dt = dt
                    msg = obj.get("message") or {}
                    if not modelo and msg.get("model"):
                        modelo = str(msg["model"])
                    role = msg.get("role") or obj.get("type")
                    if role == "user" and not titulo:
                        txt = _text_from_content(msg.get("content"))
                        if txt and not txt.startswith("<"):
                            titulo = re.sub(r"\s+", " ", txt)[:80]
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    ctx = _ctx_from_usage(usage)
                    if ctx > 0:
                        last_ctx = ctx
                    mid = msg.get("id") or obj.get("uuid")
                    if mid and mid in seen:
                        continue
                    if mid:
                        seen.add(mid)
                    in_tok += int(usage.get("input_tokens") or 0)
                    out_tok += int(usage.get("output_tokens") or 0)
                    cache_tok += int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
        except OSError:
            continue

        acum = in_tok + out_tok + cache_tok
        total_tokens += acum
        if last_dt is None:
            last_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        child_cnt, child_tok, child_subs = _scan_subagents(p, cfg, depth=depth + 1)
        count += child_cnt
        total_tokens += child_tok
        subs.append({
            "id": p.stem,
            "origem": "claude",
            "is_sub": True,
            "agente": agente or "subagente",
            "modelo": modelo,
            "titulo": titulo or p.stem,
            "contexto_atual": last_ctx,
            "tokens": last_ctx,
            "tokens_acumulados": acum,
            "entrada": in_tok,
            "saida": out_tok,
            "cache": cache_tok,
            "janela_contexto": janela,
            "pct_contexto": min(100, round((last_ctx / janela) * 100)) if last_ctx else 0,
            "nivel": _level(last_ctx, cfg),
            "atualizado": last_dt.isoformat(),
            "tamanho_kb": size_kb,
            "subsessoes": child_subs,
            "subagentes": child_cnt,
            "caminho": str(p),
        })
    return count, total_tokens, subs


def _parse_claude_session(path, cfg, meta_map=None):
    sid = path.stem
    in_tok = out_tok = cache_tok = 0
    last_ctx = 0
    seen_ids = set()
    first_dt = last_dt = None
    cwd = ""
    titulo = ""
    custom_title = ""
    agent_name = ""
    ai_title = ""
    parent_id = ""
    arquivos = []
    seen_files = set()

    try:
        st = path.stat()
        size_kb = round(st.st_size / 1024, 1)
    except OSError:
        return None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if not cwd and obj.get("cwd"):
                    cwd = str(obj["cwd"])
                otype = obj.get("type")
                if otype == "custom-title" and obj.get("customTitle"):
                    custom_title = str(obj["customTitle"]).strip()
                elif otype == "agent-name" and obj.get("agentName"):
                    agent_name = str(obj["agentName"]).strip()
                elif otype == "ai-title" and obj.get("aiTitle"):
                    ai_title = str(obj["aiTitle"]).strip()
                elif otype == "derived-from":
                    for ref in obj.get("sessions") or []:
                        if (
                            isinstance(ref, dict)
                            and ref.get("via") == "launch"
                            and ref.get("id")
                            and ref.get("id") != sid
                        ):
                            parent_id = str(ref["id"])
                dt = _parse_ts(obj.get("timestamp"))
                if dt:
                    if first_dt is None or dt < first_dt:
                        first_dt = dt
                    if last_dt is None or dt > last_dt:
                        last_dt = dt
                msg = obj.get("message") or {}
                role = msg.get("role") or otype
                if role == "user" and not titulo:
                    txt = _text_from_content(msg.get("content"))
                    low = txt.lower().strip()
                    if (
                        txt
                        and not txt.startswith("<")
                        and not low.startswith("tool loaded")
                        and not low.startswith("too loaded")
                    ):
                        titulo = re.sub(r"\s+", " ", txt)[:90]
                if isinstance(msg.get("usage"), dict):
                    u = msg["usage"]
                    ctx = _ctx_from_usage(u)
                    if ctx > 0:
                        last_ctx = ctx
                    mid = msg.get("id") or obj.get("uuid")
                    if not mid or mid not in seen_ids:
                        if mid:
                            seen_ids.add(mid)
                        in_tok += int(u.get("input_tokens") or 0)
                        out_tok += int(u.get("output_tokens") or 0)
                        cache_tok += int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                content = msg.get("content")
                if isinstance(content, list) and len(arquivos) < 12:
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            inp = block.get("input") or {}
                            fp = inp.get("file_path") or inp.get("path")
                            if fp and isinstance(fp, str) and fp not in seen_files and len(arquivos) < 12:
                                seen_files.add(fp)
                                arquivos.append(fp)
    except OSError:
        return None

    sub_count, sub_tok, subs = _scan_subagents(path, cfg)
    acum_tok = in_tok + out_tok + cache_tok
    janela = max(1, int(cfg.get("janela_contexto_tokens") or 400000))
    now = datetime.now(timezone.utc)
    if last_dt is None:
        last_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    ativa = (now - last_dt).total_seconds() < 600
    proj_nome = Path(cwd).name if cwd else path.parent.name
    if meta_map is None:
        meta_map = orq.load().get("sessoes_meta") or {}
    custom = meta_map.get(f"claude:{sid}") or {}

    nome_real = custom.get("titulo") or custom_title or agent_name or ai_title or titulo or sid
    return {
        "id": sid,
        "parent_id": parent_id,
        "origem": "claude",
        "projeto": proj_nome,
        "pasta": cwd,
        "titulo": nome_real,
        "grupo": custom.get("grupo") or "",
        "status": "ativa" if ativa else "inativa",
        "inicio": first_dt.isoformat() if first_dt else None,
        "atualizado": last_dt.isoformat() if last_dt else None,
        "contexto_atual": last_ctx,
        "janela_contexto": janela,
        "pct_contexto": min(100, round((last_ctx / janela) * 100)) if last_ctx else 0,
        "tokens": last_ctx,
        "tokens_acumulados": acum_tok,
        "entrada": in_tok,
        "saida": out_tok,
        "cache": cache_tok,
        "subagentes": sub_count,
        "subagentes_tokens": sub_tok,
        "subagentes_lista": subs,
        "subsessoes": [],
        "tamanho_kb": size_kb,
        "nivel": _level(last_ctx, cfg),
        "arquivos": arquivos[:10],
        "caminho": str(path),
        "lixeira": False,
    }


def _nest_sessions(items):
    """Agrupa sessões filhas (`derived-from` via `launch`) dentro das sessões pai."""
    by_id = {it["id"]: it for it in items}
    roots = []
    for it in items:
        pid = it.get("parent_id")
        if pid and pid in by_id and pid != it["id"]:
            parent = by_id[pid]
            child_copy = dict(it)
            child_copy["is_sub"] = True
            child_copy["agente"] = child_copy.get("agente") or "sessão filha"
            parent.setdefault("subsessoes", []).append(child_copy)
        else:
            roots.append(it)

    def _update_counts(node):
        subs = node.get("subsessoes") or []
        subs.sort(key=lambda x: x.get("atualizado") or "", reverse=True)
        total = 0
        for ch in subs:
            total += 1 + _update_counts(ch)
        node["subsessoes_count"] = total
        return total

    for r in roots:
        _update_counts(r)
    roots.sort(key=lambda x: x.get("atualizado") or "", reverse=True)
    return roots


def list_claude(cfg=None, dias=1, limite=40, max_age_s=None):
    """Lista sessões do Claude Code filtrando por mtime ANTES de abrir os arquivos."""
    full_cfg = orq.load()
    cfg = cfg or get_config()
    meta_map = full_cfg.get("sessoes_meta") or {}
    root = _claude_projects_dir()
    if not root.is_dir():
        return []

    now_ts = datetime.now(timezone.utc).timestamp()
    cutoff = None
    if max_age_s is not None:
        cutoff = now_ts - float(max_age_s)
    elif dias is not None and int(dias) > 0:
        if int(dias) == 1:
            # "Hoje": desde 00:00 local (ou últimas 24h se for mais amplo).
            local_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            cutoff = min(local_start, now_ts - 86400)
        else:
            cutoff = now_ts - int(dias) * 86400

    candidates = []
    for p in root.rglob("*.jsonl"):
        if "subagents" in p.parts:
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if cutoff is not None and mt < cutoff:
            continue
        candidates.append((mt, p))

    candidates.sort(key=lambda x: x[0], reverse=True)
    if limite and int(limite) > 0:
        candidates = candidates[: int(limite)]

    out = []
    for _, p in candidates:
        item = _parse_claude_session(p, cfg, meta_map=meta_map)
        if item:
            out.append(item)
    return _nest_sessions(out)


def _find_claude_jsonl(session_id):
    sid = _check_id(session_id)
    root = _claude_projects_dir()
    if not root.is_dir():
        raise ValueError(f"sessão não encontrada: {sid}")
    for p in root.rglob(f"{sid}.jsonl"):
        if "subagents" not in p.parts:
            return p
    raise ValueError(f"sessão não encontrada: {sid}")


def save_local_meta(origem, session_id, titulo=None, grupo=None):
    sid = _check_id(session_id)
    cfg = orq.load()
    meta = cfg.setdefault("sessoes_meta", {})
    key = f"{origem}:{sid}"
    entry = meta.get(key) or {}
    if titulo is not None:
        entry["titulo"] = str(titulo).strip()[:120]
    if grupo is not None:
        entry["grupo"] = str(grupo).strip()[:60]
    meta[key] = entry
    orq.save(cfg)
    return {"ok": True, "meta": entry}


# ---------------------------------------------------------------------------
# Lixeira de sessões do Claude Code
# ---------------------------------------------------------------------------
def trash_session(session_id):
    path = _find_claude_jsonl(session_id)
    sid = path.stem
    cfg = get_config()
    info = _parse_claude_session(path, cfg) or {"titulo": sid, "projeto": path.parent.name, "tokens": 0}
    dest = _trash_dir() / sid
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    dst_jsonl = dest / path.name
    shutil.move(str(path), str(dst_jsonl))
    sub_src = path.with_suffix("")
    has_sub = False
    if sub_src.is_dir():
        shutil.move(str(sub_src), str(dest / sub_src.name))
        has_sub = True
    meta = {
        "id": sid,
        "titulo": info.get("titulo") or sid,
        "projeto": info.get("projeto") or "",
        "pasta": info.get("pasta") or "",
        "tokens": info.get("tokens") or 0,
        "orig_jsonl": str(path),
        "orig_dir": str(sub_src) if has_sub else "",
        "removido_em": datetime.now(timezone.utc).isoformat(),
    }
    (dest / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "id": sid}


def list_trash():
    td = _trash_dir()
    if not td.is_dir():
        return []
    out = []
    for d in td.iterdir():
        if not d.is_dir():
            continue
        mf = d / "meta.json"
        if not mf.exists():
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
            meta["lixeira"] = True
            meta["origem"] = "claude"
            meta["status"] = "lixeira"
            out.append(meta)
        except ValueError:
            continue
    out.sort(key=lambda x: x.get("removido_em") or "", reverse=True)
    return out


def restore_session(session_id):
    sid = _check_id(session_id)
    src = _trash_dir() / sid
    mf = src / "meta.json"
    if not mf.exists():
        raise ValueError(f"sessão não está na lixeira: {sid}")
    meta = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
    orig_jsonl = Path(meta["orig_jsonl"])
    orig_jsonl.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src / orig_jsonl.name), str(orig_jsonl))
    if meta.get("orig_dir"):
        sub_bak = src / Path(meta["orig_dir"]).name
        if sub_bak.is_dir():
            shutil.move(str(sub_bak), meta["orig_dir"])
    shutil.rmtree(src, ignore_errors=True)
    return {"ok": True, "id": sid}


def delete_permanent(session_id):
    sid = _check_id(session_id)
    src = _trash_dir() / sid
    if not src.is_dir():
        raise ValueError(f"sessão não está na lixeira: {sid}")
    shutil.rmtree(src)
    return {"ok": True, "id": sid}


# ---------------------------------------------------------------------------
# Antigravity ConversationService (opcional — degrada com aviso se offline)
# ---------------------------------------------------------------------------
def _agy_call(method, body, timeout=8):
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError("API local do Antigravity indisponível neste ambiente")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise RuntimeError(f"Falha ao conectar no Antigravity: {exc}")


def list_agy():
    try:
        data = _agy_call("ListConversations", {"pageSize": 50, "includeArchived": True})
    except RuntimeError as exc:
        return [], str(exc)
    out = []
    for c in data.get("conversations") or []:
        ann = c.get("annotations") or {}
        st = c.get("state") or {}
        rs = st.get("runState") or ""
        status = "running" if "RUNNING" in rs else ("cancelling" if "CANCELLING" in rs else "idle")
        out.append({
            "id": c.get("id", ""),
            "origem": "agy",
            "projeto": "Antigravity",
            "titulo": ann.get("title") or st.get("summary") or c.get("id", ""),
            "grupo": ann.get("conversationGroupId") or "",
            "tags": ann.get("tags") or [],
            "fixada": bool(ann.get("pinned")),
            "arquivada": bool(ann.get("archived")),
            "favorita": bool(ann.get("starred")),
            "status": status,
            "atualizado": st.get("updateTime"),
            "tokens": None,
            "nivel": "ok",
            "lixeira": False,
        })
    return out, None


def update_agy(conv_id, title=None, archived=None, pinned=None, starred=None, tags=None, group_id=None):
    cid = _check_id(conv_id)
    ann = {}
    if title is not None:
        ann["title"] = str(title).strip()[:120]
    if archived is not None:
        ann["archived"] = bool(archived)
    if pinned is not None:
        ann["pinned"] = bool(pinned)
    if starred is not None:
        ann["starred"] = bool(starred)
    if tags is not None:
        ann["tags"] = [str(t).strip() for t in tags if str(t).strip()]
    if group_id is not None:
        ann["conversationGroupId"] = str(group_id).strip()
    return _agy_call("UpdateConversation", {"conversationId": cid, "annotations": ann})


def delete_agy(conv_id):
    cid = _check_id(conv_id)
    return _agy_call("DeleteConversation", {"conversationId": cid})


def create_agy(prompt_text, title=None):
    body = {"prompt": [{"text": str(prompt_text)}]}
    if title:
        body["title"] = str(title).strip()[:120]
    return _agy_call("CreateConversation", body)


# ---------------------------------------------------------------------------
# Handoff mínimo + Abrir nova sessão
# ---------------------------------------------------------------------------
def _extract_claude_digest(path, max_chars):
    titulo = ""
    cwd = ""
    arquivos = []
    seen_files = set()
    ultimos_user = []
    ultimos_asst = []

    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not cwd and obj.get("cwd"):
            cwd = str(obj["cwd"])
        msg = obj.get("message") or {}
        role = msg.get("role") or obj.get("type")
        txt = _text_from_content(msg.get("content"))
        if role == "user" and txt and not txt.startswith("<"):
            clean = re.sub(r"\s+", " ", txt)
            if not titulo:
                titulo = clean[:180]
            ultimos_user.append(clean[:220])
        elif role == "assistant" and txt:
            ultimos_asst.append(re.sub(r"\s+", " ", txt)[:260])
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    inp = block.get("input") or {}
                    fp = inp.get("file_path") or inp.get("path")
                    if fp and isinstance(fp, str) and fp not in seen_files:
                        seen_files.add(fp)
                        arquivos.append(fp)

    parts = [f"OBJETIVO:\n{titulo or 'Continuar tarefa anterior.'}"]
    if cwd:
        parts.append(f"PROJETO:\n{cwd}")
    if arquivos:
        parts.append("ARQUIVOS TOCADOS:\n" + "\n".join(f"- {a}" for a in arquivos[-8:]))
    if ultimos_user[-2:]:
        parts.append("ÚLTIMOS PEDIDOS:\n" + "\n".join(f"- {u}" for u in ultimos_user[-2:]))
    if ultimos_asst[-1:]:
        parts.append("ÚLTIMO ESTADO:\n" + ultimos_asst[-1])
    parts.append("PRÓXIMO PASSO:\nContinue exatamente de onde parou, sem reler todo o histórico.")
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text, cwd


def generate_handoff(origem, session_id, usar_gemini=False):
    cfg = get_config()
    max_chars = int(cfg["handoff_max_chars"])
    pasta = ""
    if origem == "claude":
        path = _find_claude_jsonl(session_id)
        texto, pasta = _extract_claude_digest(path, max_chars)
    else:
        texto = (
            f"OBJETIVO:\nContinuar conversa do Antigravity ({session_id}).\n\n"
            "PRÓXIMO PASSO:\nRetome a tarefa com contexto mínimo."
        )[:max_chars]

    if usar_gemini and orq.AGY.exists():
        prompt = (
            f"Resuma em português o handoff abaixo em no máximo {max_chars} caracteres. "
            "Mantenha apenas: OBJETIVO, ARQUIVOS TOCADOS, DECISÕES e PRÓXIMO PASSO. "
            "Não invente fatos.\n\n" + texto
        )
        try:
            r = orq.call([str(orq.AGY), "-m", cfg["handoff_modelo"], "-p", prompt], timeout=60)
            out = (r.stdout or "").strip()
            if r.returncode == 0 and out:
                texto = out[:max_chars]
        except (OSError, subprocess.TimeoutExpired):
            pass

    return {"ok": True, "handoff": texto, "pasta": pasta, "max_chars": max_chars}


def open_new_session(destino, handoff, pasta=None, titulo=None):
    cfg = get_config()
    texto = str(handoff or "").strip()[: int(cfg["handoff_max_chars"])]
    if not texto:
        raise ValueError("handoff vazio")

    if destino == "antigravity":
        res = create_agy(texto, title=titulo or "Continuação (handoff)")
        return {"ok": True, "destino": "antigravity", "resultado": res}

    if destino == "claude":
        cwd = pasta if pasta and Path(pasta).is_dir() else str(Path.home())
        # Salva o handoff num arquivo temporário para evitar problemas de escape/comprimento no cmd.exe.
        fd, hf_path = tempfile.mkstemp(prefix="maestro-handoff-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(texto)
        if os.name == "nt":
            prompt_cmd = f"Leia o arquivo {hf_path} e continue a tarefa a partir desse handoff mínimo."
            subprocess.Popen(
                ["cmd", "/c", "start", "Claude Code", "/D", cwd, "claude", prompt_cmd],
                shell=False,
            )
        else:
            subprocess.Popen(["claude", texto], cwd=cwd)
        return {"ok": True, "destino": "claude", "handoff_arquivo": hf_path, "pasta": cwd}

    raise ValueError(f"destino inválido: {destino}")


def check_auto_handoff():
    cfg = get_config()
    if not cfg["auto_handoff_ativo"]:
        return {"ativo": False, "disparadas": []}
    limite = int(cfg["auto_handoff_limite_tokens"])
    destino = cfg["auto_handoff_destino"]
    state = _load_state()
    disparadas = []

    for s in list_claude(cfg, max_age_s=1800, limite=20):
        sid = s["id"]
        if sid in state["disparadas"]:
            continue
        if s["tokens"] >= limite and s["status"] == "ativa":
            h = generate_handoff("claude", sid, usar_gemini=False)
            now_iso = datetime.now(timezone.utc).isoformat()
            if destino == "perguntar":
                state["pendentes"].append({
                    "id": sid,
                    "titulo": s["titulo"],
                    "projeto": s["projeto"],
                    "pasta": s["pasta"],
                    "tokens": s["tokens"],
                    "handoff": h["handoff"],
                    "criado_em": now_iso,
                })
                state["disparadas"][sid] = {"em": now_iso, "modo": "pendente"}
            else:
                try:
                    open_new_session(destino, h["handoff"], pasta=s["pasta"], titulo=f"Cont: {s['titulo'][:50]}")
                    state["disparadas"][sid] = {"em": now_iso, "modo": destino}
                except (OSError, RuntimeError, ValueError) as exc:
                    state["disparadas"][sid] = {"em": now_iso, "modo": "erro", "erro": str(exc)}
            disparadas.append(sid)

    if disparadas:
        _save_state(state)
    return {"ativo": True, "disparadas": disparadas, "pendentes": state["pendentes"]}


def dismiss_pending(session_id):
    sid = _check_id(session_id)
    state = _load_state()
    state["pendentes"] = [p for p in state["pendentes"] if p.get("id") != sid]
    _save_state(state)
    return {"ok": True}


def list_all(dias=1, limite=40, incluir_agy=True):
    cfg = get_config()
    claude = list_claude(cfg, dias=dias, limite=limite)
    if incluir_agy:
        agy, agy_erro = list_agy()
    else:
        agy, agy_erro = [], None
    trash = list_trash()
    state = _load_state()
    return {
        "config": cfg,
        "claude": claude,
        "antigravity": agy,
        "agy_erro": agy_erro,
        "lixeira": trash,
        "pendentes": state["pendentes"],
        "dias": int(dias) if dias is not None else 0,
        "limite": int(limite) if limite is not None else 0,
    }


def test():
    with tempfile.TemporaryDirectory() as tmp:
        old = os.environ.get("ORQ_HOME")
        os.environ["ORQ_HOME"] = tmp
        real = (orq.CONFIG, orq.AGENTS, orq.HISTORY)
        try:
            h = Path(tmp)
            orq.CONFIG = h / ".claude" / "orquestrador.json"
            orq.AGENTS = h / ".claude" / "agents"
            orq.HISTORY = h / ".claude" / "orquestrador-historico.jsonl"
            orq.AGENTS.mkdir(parents=True)
            (orq.AGENTS / "explorer.md").write_text("---\nname: explorer\nmodel: haiku\n---\n\nLe.\n", encoding="utf-8")

            # Config save & validate
            res = save_config({
                "janela_contexto_tokens": 200000,
                "alerta_amarelo_tokens": 50000,
                "alerta_vermelho_tokens": 100000,
                "auto_handoff_ativo": True,
                "auto_handoff_limite_tokens": 100000,
                "auto_handoff_destino": "perguntar",
                "handoff_max_chars": 600,
                "handoff_modelo": "gemini-4-hydrogen-low",
                "intervalo_checagem_s": 10,
            })
            assert res["ok"] and get_config()["handoff_max_chars"] == 600

            # Fake Claude session above threshold (contexto real = input + cache_read + cache_creation do último turno)
            cdir = h / ".claude" / "projects" / "meu-proj"
            cdir.mkdir(parents=True)
            now = datetime.now(timezone.utc).isoformat()
            lines = [
                {"type": "user", "cwd": str(h), "timestamp": now, "message": {"role": "user", "content": "Implementar aba de sessoes"}},
                {"type": "assistant", "cwd": str(h), "timestamp": now, "message": {"id": "m1", "role": "assistant", "usage": {"input_tokens": 60000, "cache_read_input_tokens": 50000, "output_tokens": 20000}, "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "sessoes.py"}}]}},
            ]
            (cdir / "sessA.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

            listed = list_claude()
            assert len(listed) == 1
            assert listed[0]["contexto_atual"] == 110000
            assert listed[0]["nivel"] == "bad"

            # Handoff capped to max_chars
            hf = generate_handoff("claude", "sessA", usar_gemini=False)
            assert len(hf["handoff"]) <= 600
            assert "sessoes.py" in hf["handoff"]

            # Auto-handoff loop guard (mode "perguntar")
            chk1 = check_auto_handoff()
            assert chk1["disparadas"] == ["sessA"]
            chk2 = check_auto_handoff()
            assert chk2["disparadas"] == []

            # Trash -> list -> restore -> trash -> delete permanent
            trash_session("sessA")
            assert list_claude() == []
            assert len(list_trash()) == 1
            restore_session("sessA")
            assert len(list_claude()) == 1
            trash_session("sessA")
            delete_permanent("sessA")
            assert list_trash() == []
            print("ok")
        finally:
            orq.CONFIG, orq.AGENTS, orq.HISTORY = real
            if old is None:
                os.environ.pop("ORQ_HOME", None)
            else:
                os.environ["ORQ_HOME"] = old


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        test()
    else:
        print("uso: python sessoes.py test")
