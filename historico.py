"""historico.py — lê logs do Gemini (orquestrador-historico.jsonl) e sessões do Claude Code (somente leitura)."""
import json, os, re, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import orq


def _home():
    return Path(os.environ.get("ORQ_HOME") or Path.home())


def _history_file():
    return _home() / ".claude" / "orquestrador-historico.jsonl"


def _active_file():
    return _home() / ".claude" / "orquestrador-ativos.json"


_SESSION_CACHE = {}  # (path_str, folder_norm) -> (mtime_ns, size, session_dict_or_None)
_PROJ_DIRS_CACHE = {}  # folder_norm -> (ts, [Path, ...])


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _project_claude_dirs(folder_norm):
    """Retorna apenas as pastas em ~/.claude/projects que pertencem a `folder_norm` (cache 30s)."""
    base = _claude_projects_dir()
    if not base.is_dir():
        return []
    if not folder_norm:
        return [d for d in base.iterdir() if d.is_dir()]
    now = datetime.now(timezone.utc).timestamp()
    cached = _PROJ_DIRS_CACHE.get(folder_norm)
    if cached and (now - cached[0]) < 30:
        return cached[1]
    proj_name = Path(folder_norm).name.lower()
    matched = []
    for d in base.iterdir():
        if not d.is_dir():
            continue
        if proj_name and proj_name in d.name.lower():
            matched.append(d)
    # Fallback seguro se nenhum nome de pasta casar (ex.: pasta renomeada/link)
    if not matched:
        matched = [d for d in base.iterdir() if d.is_dir()]
    _PROJ_DIRS_CACHE[folder_norm] = (now, matched)
    return matched


def _latest_sig(folder_norm):
    """Assinatura rápida (0 parsing) apenas do projeto selecionado."""
    parts = []
    hf = _history_file()
    if hf.exists():
        try:
            st = hf.stat()
            parts.append(f"h:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            pass
    af = _active_file()
    if af.exists():
        try:
            st = af.stat()
            parts.append(f"a:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            pass
    newest_mt = 0
    newest_sz = 0
    for d in _project_claude_dirs(folder_norm):
        for p in d.rglob("*.jsonl"):
            if "subagents" in p.parts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime_ns > newest_mt:
                newest_mt = st.st_mtime_ns
                newest_sz = st.st_size
    parts.append(f"c:{newest_mt}:{newest_sz}")
    return "|".join(parts)


def list_active(folder=None):
    """Retorna agentes rodando agora (Gemini via orquestrador-ativos.json + Claude subagentes recentes) + sig."""
    folder_norm = _norm_path(Path(folder).resolve()) if folder else None
    now = datetime.now(timezone.utc)
    ativos = []

    # 1. Gemini via orquestrador-ativos.json (limpa PIDs mortos)
    af = _active_file()
    if af.exists():
        try:
            raw = json.loads(af.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                kept = {}
                changed = False
                for rid, item in raw.items():
                    if not isinstance(item, dict):
                        changed = True
                        continue
                    if not _pid_alive(item.get("pid")):
                        changed = True
                        continue
                    kept[rid] = item
                    if folder_norm and not _same_dir(item.get("projeto", ""), folder_norm):
                        continue
                    dt = _parse_ts(item.get("inicio"))
                    elapsed = max(0, int((now - dt).total_seconds())) if dt else 0
                    ativos.append({
                        "id": rid,
                        "side": "gemini",
                        "agent": item.get("agent", "?"),
                        "model": item.get("model", "gemini"),
                        "projeto": Path(item.get("projeto", "")).name or item.get("projeto", ""),
                        "ask": item.get("ask", ""),
                        "elapsedS": elapsed,
                        "inicio": item.get("inicio"),
                    })
                if changed:
                    tmp = af.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp.replace(af)
        except (OSError, ValueError):
            pass

    # 2. Claude Code subagentes modificados nos últimos 30s (varre apenas pastas do projeto!)
    cutoff = now.timestamp() - 30
    for d in _project_claude_dirs(folder_norm):
        for p in d.rglob("*.jsonl"):
            if "subagents" not in p.parts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            # Descobre o cwd do subagente (ou da sessão pai) para não vazar entre projetos
            sub_cwd = ""
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for _ in range(15):
                        ln = fh.readline()
                        if not ln:
                            break
                        if '"cwd"' in ln:
                            obj = json.loads(ln)
                            if obj.get("cwd"):
                                sub_cwd = str(obj["cwd"])
                                break
            except (OSError, ValueError):
                pass
            if not sub_cwd:
                parent_jsonl = p.parent.parent.with_suffix(".jsonl")
                if parent_jsonl.exists():
                    try:
                        with parent_jsonl.open("r", encoding="utf-8", errors="replace") as fh:
                            for _ in range(15):
                                ln = fh.readline()
                                if not ln:
                                    break
                                if '"cwd"' in ln:
                                    obj = json.loads(ln)
                                    if obj.get("cwd"):
                                        sub_cwd = str(obj["cwd"])
                                        break
                    except (OSError, ValueError):
                        pass
            if folder_norm and sub_cwd and not _same_dir(sub_cwd, folder_norm):
                continue
            meta_path = p.with_suffix(".meta.json")
            agent_name = "subagente"
            model_name = "claude"
            desc = ""
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                    agent_name = str(meta.get("agentType") or meta.get("subagentType") or agent_name)
                    model_name = str(meta.get("model") or model_name)
                    desc = str(meta.get("description") or "")[:180]
                except (OSError, ValueError):
                    pass
            elapsed = max(0, int(now.timestamp() - st.st_ctime)) if hasattr(st, "st_ctime") else 0
            proj_label = Path(sub_cwd).name if sub_cwd else (p.parent.parent.parent.name if len(p.parts) >= 4 else "Claude Code")
            ativos.append({
                "id": f"cs-{p.stem[:10]}",
                "side": "claude",
                "agent": agent_name,
                "model": model_name,
                "projeto": proj_label,
                "ask": desc or p.stem,
                "elapsedS": elapsed,
                "inicio": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            })

    return {"ativos": ativos, "sig": _latest_sig(folder_norm), "ultimoProjeto": last_project()}


def last_project():
    """Retorna o projeto cadastrado com agente ativo agora, ou o último projeto usado no histórico Gemini."""
    registered = list(orq.load().get("projetos", {}).keys())
    if not registered:
        return None

    def _match(raw_path):
        if not raw_path:
            return None
        for reg in registered:
            if _same_dir(raw_path, reg):
                return reg
        return None

    # 1. Agente Gemini rodando agora
    af = _active_file()
    if af.exists():
        try:
            raw = json.loads(af.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                items = [v for v in raw.values() if isinstance(v, dict) and _pid_alive(v.get("pid"))]
                items.sort(key=lambda x: x.get("inicio") or "", reverse=True)
                for it in items:
                    hit = _match(it.get("projeto"))
                    if hit:
                        return hit
        except (OSError, ValueError):
            pass

    # 2. Último registro em orquestrador-historico.jsonl
    hf = _history_file()
    if hf.exists():
        try:
            lines = hf.read_text(encoding="utf-8", errors="replace").splitlines()
            for ln in reversed(lines):
                if not ln.strip():
                    continue
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                hit = _match(e.get("projeto"))
                if hit:
                    return hit
        except OSError:
            pass

    return registered[0]


def _claude_projects_dir():
    return _home() / ".claude" / "projects"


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


def _norm_path(p):
    try:
        return str(Path(p).resolve()).lower()
    except OSError:
        return str(p).lower().rstrip("\\/")


def _same_dir(a, b):
    if not a or not b:
        return False
    if _norm_path(a) == _norm_path(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _load_gemini_entries(folder_norm):
    hf = _history_file()
    if not hf.exists():
        return []
    out = []
    for ln in hf.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if not _same_dir(e.get("projeto", ""), folder_norm):
            continue
        dt = _parse_ts(e.get("ts"))
        out.append({
            "id": f"g-{len(out)}-{e.get('ts', '')}",
            "ts": e.get("ts"),
            "dt": dt,
            "agent": e.get("agente", "?"),
            "side": "gemini",
            "model": e.get("modelo", "gemini"),
            "durS": float(e.get("duracao_s") or 0),
            "inTok": int(e.get("entrada") or 0),
            "outTok": int(e.get("saida") or 0),
            "status": "ok" if e.get("status") == "ok" else "erro",
            "ask": e.get("pedido", ""),
            "res": e.get("resposta", ""),
        })
    return out


def _load_subagent_totals(session_jsonl):
    """Map toolUseId -> {model, inTok, outTok, durS} from <session>/subagents/*.jsonl (read-only)."""
    sub_dir = session_jsonl.with_suffix("") / "subagents"
    if not sub_dir.is_dir():
        return {}
    totals = {}
    for p in sub_dir.glob("*.jsonl"):
        meta_path = p.with_suffix(".meta.json")
        tool_use_id = None
        meta_model = ""
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                tool_use_id = meta.get("toolUseId")
                meta_model = str(meta.get("model") or "")
            except (ValueError, OSError):
                pass
        if not tool_use_id:
            continue
        in_tok = out_tok = cache_tok = 0
        seen = set()
        mod = meta_model
        first_dt = last_dt = None
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for ln in lines:
            if not ln.strip():
                continue
            try:
                o = json.loads(ln)
            except ValueError:
                continue
            dt = _parse_ts(o.get("timestamp"))
            if dt:
                if first_dt is None or dt < first_dt:
                    first_dt = dt
                if last_dt is None or dt > last_dt:
                    last_dt = dt
            m = o.get("message") or {}
            if m.get("role") == "assistant":
                if m.get("model"):
                    mod = str(m["model"])
                u = m.get("usage") or {}
                mid = m.get("id") or o.get("uuid")
                if u and (mid is None or mid not in seen):
                    if mid is not None:
                        seen.add(mid)
                    in_tok += int(u.get("input_tokens") or 0)
                    cache_tok += int(u.get("cache_read_input_tokens") or 0)
                    out_tok += int(u.get("output_tokens") or 0)
        dur_s = round((last_dt - first_dt).total_seconds(), 1) if (first_dt and last_dt) else 0.0
        totals[tool_use_id] = {"model": mod, "inTok": in_tok, "outTok": out_tok, "cacheTok": cache_tok, "durS": max(0.0, dur_s)}
    return totals


def _read_claude_session(jsonl_path, folder_norm):
    """Extract compact session summary & Agent(...) steps from a Claude Code JSONL log (read-only)."""
    custom_title = ""
    fallback_title = ""
    cwd = ""
    first_dt = None
    last_dt = None
    steps = []
    maestro_model = ""
    maestro_in = 0
    maestro_cache = 0
    maestro_out = 0
    seen_msg_ids = set()
    seen_tool_ids = set()
    orq_calls = []
    sub_totals = _load_subagent_totals(jsonl_path)
    try:
        raw_lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not cwd and obj.get("cwd"):
            cwd = str(obj["cwd"])
        dt = _parse_ts(obj.get("timestamp"))
        if dt:
            if first_dt is None or dt < first_dt:
                first_dt = dt
            if last_dt is None or dt > last_dt:
                last_dt = dt

        otype = obj.get("type")
        # Real session title saved by Claude Code (always wins over raw prompt text)
        if otype == "custom-title" and obj.get("customTitle"):
            custom_title = str(obj["customTitle"]).strip()[:120]
            continue
        if otype == "agent-name" and obj.get("agentName") and not custom_title:
            custom_title = str(obj["agentName"]).strip()[:120]
            continue

        msg = obj.get("message") or {}
        role = msg.get("role") or otype
        content = msg.get("content")

        # Fallback: first real user prompt (skip system tags and interruption notices)
        if not fallback_title and role == "user":
            txt = ""
            if isinstance(content, str):
                txt = content
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        txt = part.get("text", "")
                        break
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and not txt.startswith("<") and not txt.lower().startswith("[request interrupted"):
                fallback_title = txt[:120]

        # Track main Claude Code session (maestro) model & tokens per unique assistant message
        if role == "assistant":
            usage = msg.get("usage") or {}
            mid = msg.get("id") or obj.get("uuid")
            if msg.get("model"):
                maestro_model = str(msg["model"])
            if usage and (mid is None or mid not in seen_msg_ids):
                if mid is not None:
                    seen_msg_ids.add(mid)
                maestro_in += int(usage.get("input_tokens") or 0)
                maestro_cache += int(usage.get("cache_read_input_tokens") or 0)
                maestro_out += int(usage.get("output_tokens") or 0)

        # Extract native Agent(...) / Task(...) tool calls
        if isinstance(content, list) and role == "assistant":
            usage = msg.get("usage") or {}
            in_tok = int(usage.get("input_tokens") or 0)
            cache_tok = int(usage.get("cache_read_input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            model = str(msg.get("model") or "claude")
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                tname = part.get("name", "")
                if tname == "Bash":
                    tid = part.get("id")
                    if tid and tid in seen_tool_ids:
                        continue
                    inp = part.get("input") or {}
                    cmd = str(inp.get("command") or "")
                    m_orq = re.search(r"orq\.py[\"']?\s+run\s+([a-zA-Z0-9_-]+)", cmd)
                    if m_orq:
                        if tid:
                            seen_tool_ids.add(tid)
                        orq_calls.append({"agent": m_orq.group(1), "cmd": cmd.lower(), "dt": dt, "used": False})
                    continue
                if tname not in ("Agent", "Task"):
                    continue
                tid = part.get("id")
                if tid:
                    if tid in seen_tool_ids:
                        continue
                    seen_tool_ids.add(tid)
                inp = part.get("input") or {}
                sub_type = inp.get("subagent_type") or inp.get("agent") or "agent"
                desc = inp.get("description") or inp.get("prompt", "")
                desc = re.sub(r"\s+", " ", str(desc)).strip()[:240]
                m_override = inp.get("model") or model
                sub_stat = sub_totals.get(part.get("id"))
                steps.append({
                    "id": f"c-{jsonl_path.stem[:8]}-{len(steps)}",
                    "ts": obj.get("timestamp"),
                    "dt": dt,
                    "agent": sub_type,
                    "side": "claude",
                    "model": str((sub_stat or {}).get("model") or m_override),
                    "durS": float((sub_stat or {}).get("durS") or 0.0),
                    "inTok": int((sub_stat or {}).get("inTok") if sub_stat else in_tok),
                    "outTok": int((sub_stat or {}).get("outTok") if sub_stat else out_tok),
                    "cacheTok": int((sub_stat or {}).get("cacheTok") if sub_stat else cache_tok),
                    "status": "ok",
                    "ask": desc,
                    "res": "Executado via agente nativo do Claude Code." + (" (tokens exatos do subagente)" if sub_stat else ""),
                })

    if not cwd or not _same_dir(cwd, folder_norm):
        return None
    title = custom_title or fallback_title
    if not title and not steps:
        return None

    maestro = None
    if maestro_model and (maestro_in + maestro_out + maestro_cache) > 0:
        maestro = {"model": maestro_model, "inTok": maestro_in, "outTok": maestro_out, "cacheTok": maestro_cache}
    return {
        "id": jsonl_path.stem,
        "sessionName": jsonl_path.stem[:18],
        "title": title or f"Sessão {jsonl_path.stem[:8]}",
        "startDt": first_dt,
        "endDt": last_dt or first_dt,
        "maestro": maestro,
        "orqCalls": orq_calls,
        "steps": steps,
    }


def _load_claude_sessions(folder_norm, max_files=40, days=None):
    base = _claude_projects_dir()
    if not base.is_dir():
        return []
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp() if days else None
    def _safe_mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return 0
    candidates = sorted(base.rglob("*.jsonl"), key=_safe_mtime, reverse=True)
    sessions = []
    for path in candidates:
        if cutoff_ts is not None:
            try:
                if path.stat().st_mtime < cutoff_ts:
                    break  # already sorted newest-first
            except OSError:
                continue
        # Skip subagent nested logs so we don't duplicate sessions
        if "subagents" in path.parts:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        ckey = (str(path), folder_norm)
        cached = _SESSION_CACHE.get(ckey)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            sess = cached[2]
        else:
            sess = _read_claude_session(path, folder_norm)
            _SESSION_CACHE[ckey] = (st.st_mtime_ns, st.st_size, sess)
        if sess:
            # Clona orqCalls.used para não poluir cache entre chamadas
            sess_copy = dict(sess)
            sess_copy["orqCalls"] = [dict(c, used=False) for c in sess.get("orqCalls", [])]
            sess_copy["steps"] = [dict(x) for x in sess.get("steps", [])]
            sessions.append(sess_copy)
            if len(sessions) >= max_files:
                break
    return sessions


def _detect_warnings(steps):
    warnings = []
    # 1. Fallback: Gemini error followed by Claude running the same agent
    for i, s in enumerate(steps):
        if s["side"] == "gemini" and s["status"] == "erro":
            for nxt in steps[i + 1:]:
                if nxt["side"] == "claude" and nxt["agent"] == s["agent"]:
                    s["status"] = "fallback"
                    warnings.append(f"Fallback: {s['agent']} falhou no Gemini e voltou ao Claude.")
                    break

    # 2. Reviewer on same side as implementer
    last_impl = None
    for s in steps:
        if s["agent"] == "implementer" and s["status"] == "ok":
            last_impl = s["side"]
        elif s["agent"] == "reviewer" and last_impl and s["side"] == last_impl:
            warnings.append(f"Desvio da regra: reviewer rodou no mesmo lado que implementou ({s['side']}).")
            last_impl = None
    return warnings


def list_project(folder, days=None):
    """Return merged sessions (Claude Code + Gemini orq.py) and weekly savings scoreboard."""
    cfg = orq.load()
    target = Path(folder).resolve()
    if not any(Path(reg).resolve() == target for reg in cfg.get("projetos", {})):
        raise ValueError("projeto não está cadastrado na aba Projetos")

    folder_norm = _norm_path(target)
    gemini_entries = _load_gemini_entries(folder_norm)
    sessions = _load_claude_sessions(folder_norm, days=days)

    # Match Gemini entries ONLY to the exact session that executed the `orq.py run <agent>` Bash command
    unmatched = []
    for g in gemini_entries:
        best_sess = None
        best_call = None
        best_score = None
        g_words = {w for w in re.findall(r"[a-z0-9_.-]{4,}", (g.get("ask") or "").lower())}
        for s in sessions:
            for call in s.get("orqCalls", []):
                if call["used"] or call["agent"] != g["agent"]:
                    continue
                if g["dt"] and call["dt"]:
                    # Log entry is written AFTER the command finishes; allow small clock skew and up to 15 min runtime
                    diff = (g["dt"] - call["dt"]).total_seconds()
                    if diff < -30 or diff > 900:
                        continue
                    dist = abs(diff)
                else:
                    dist = 999.0
                c_words = {w for w in re.findall(r"[a-z0-9_.-]{4,}", call["cmd"])}
                overlap = len(g_words & c_words)
                score = (-overlap, dist)
                if best_score is None or score < best_score:
                    best_score = score
                    best_sess = s
                    best_call = call
        if best_sess is not None and best_call is not None:
            best_call["used"] = True
            best_sess["steps"].append(g)
        else:
            unmatched.append(g)

    if unmatched:
        unmatched.sort(key=lambda x: x["dt"] or datetime.min.replace(tzinfo=timezone.utc))
        sessions.append({
            "id": "orq-direto",
            "sessionName": "orq.py direto",
            "title": "Chamadas diretas ao Gemini (orq.py)",
            "startDt": unmatched[0]["dt"],
            "endDt": unmatched[-1]["dt"],
            "steps": unmatched,
        })

    # Keep sessions that have agent steps OR a real main maestro session (so solo Claude tasks appear too!)
    sessions = [s for s in sessions if s["steps"] or s.get("maestro")]
    sessions.sort(key=lambda s: s["endDt"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    now = datetime.now(timezone.utc)
    if days is not None and int(days) == 1:
        local_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        placar_cutoff = local_start
    elif days is not None and int(days) > 1:
        placar_cutoff = now - timedelta(days=int(days))
    else:
        placar_cutoff = None
    gem_cnt, cla_cnt, tok_poupados, fallbacks_cnt, altos_cnt = 0, 0, 0, 0, 0
    out_sessions = []

    for s in sessions:
        s["steps"].sort(key=lambda x: x["dt"] or datetime.min.replace(tzinfo=timezone.utc))
        warnings = _detect_warnings(s["steps"])
        end_dt = s["endDt"]
        # Avisos calculados separadamente por dia local para o filtro de data da UI
        by_day = {}
        for st in s["steps"]:
            sdt = st.get("dt") or end_dt
            if sdt:
                dkey = sdt.astimezone().strftime("%Y-%m-%d")
            else:
                dkey = "sem-data"
            by_day.setdefault(dkey, []).append(dict(st))
        warnings_by_day = {dk: _detect_warnings(dsteps) for dk, dsteps in by_day.items()}

        # Placar conta APENAS etapas dentro do período selecionado (days)
        for st in s["steps"]:
            sdt = st.get("dt") or end_dt
            if placar_cutoff is not None and (not sdt or sdt < placar_cutoff):
                continue
            if st["side"] == "gemini":
                gem_cnt += 1
                tok_poupados += st["inTok"] + st["outTok"]
                if st["status"] == "fallback":
                    fallbacks_cnt += 1
            else:
                cla_cnt += 1
            if (st["inTok"] + st["outTok"]) > 80000:
                altos_cnt += 1

        clean_steps = []
        for st in s["steps"]:
            clean_steps.append({
                "id": st["id"],
                "ts": st["ts"],
                "agent": st["agent"],
                "side": st["side"],
                "model": st["model"],
                "durS": st["durS"],
                "inTok": st["inTok"],
                "outTok": st["outTok"],
                "cacheTok": int(st.get("cacheTok") or 0),
                "status": st["status"],
                "ask": st["ask"],
                "res": st["res"],
            })
        out_sessions.append({
            "id": s["id"],
            "sessionName": s["sessionName"],
            "title": s["title"],
            "ts": end_dt.isoformat().replace("+00:00", "Z") if end_dt else None,
            "maestro": s.get("maestro"),
            "warnings": warnings,
            "warningsByDay": warnings_by_day,
            "steps": clean_steps,
        })

    total_cnt = gem_cnt + cla_cnt
    return {
        "projeto": target.name,
        "pasta": str(target),
        "placar": {
            "geminiPct": round((gem_cnt / total_cnt) * 100) if total_cnt else 0,
            "claudePct": round((cla_cnt / total_cnt) * 100) if total_cnt else 0,
            "geminiSteps": gem_cnt,
            "claudeSteps": cla_cnt,
            "tokensPoupados": tok_poupados,
            "demandas": len(out_sessions),
            "fallbacks": fallbacks_cnt,
            "altos": altos_cnt,
        },
        "sessoes": out_sessions,
    }


def last_used(max_claude_files=20):
    """Most recent real execution per agent across Gemini log + recent Claude Code sessions of registered projects (read-only)."""
    registered = {_norm_path(p) for p in orq.load().get("projetos", {})}
    if not registered:
        return {}
    latest = {}

    def _consider(agent, side, model, dt, ts, projeto):
        if not agent or not dt or not projeto:
            return
        if _norm_path(projeto) not in registered:
            return
        prev = latest.get(agent)
        if prev is None or dt > prev["_dt"]:
            latest[agent] = {
                "_dt": dt,
                "side": side,
                "model": str(model or side),
                "ts": ts,
                "projeto": Path(projeto).name if projeto else "",
            }

    # 1. Gemini history (global JSONL)
    hf = _history_file()
    if hf.exists():
        for ln in hf.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("status") not in ("ok", "erro"):
                continue
            _consider(e.get("agente"), "gemini", e.get("modelo"), _parse_ts(e.get("ts")), e.get("ts"), e.get("projeto"))

    # 2. Recent Claude Code sessions (read-only)
    base = _claude_projects_dir()
    if base.is_dir():
        cands = sorted(base.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        seen = 0
        for path in cands:
            if "subagents" in path.parts:
                continue
            seen += 1
            if seen > max_claude_files:
                break
            try:
                raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            cwd = ""
            for ln in raw_lines:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if not cwd and obj.get("cwd"):
                    cwd = str(obj["cwd"])
                msg = obj.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                dt = _parse_ts(obj.get("timestamp"))
                fallback_model = str(msg.get("model") or "claude")
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "tool_use":
                        continue
                    if part.get("name") not in ("Agent", "Task"):
                        continue
                    inp = part.get("input") or {}
                    sub = inp.get("subagent_type") or inp.get("agent")
                    mod = inp.get("model") or fallback_model
                    _consider(sub, "claude", mod, dt, obj.get("timestamp"), cwd)

    return {k: {fk: fv for fk, fv in v.items() if fk != "_dt"} for k, v in latest.items()}


def clean_old(days=30):
    """Remove entries older than `days` ONLY from orquestrador-historico.jsonl (never touches Claude logs)."""
    days = int(days)
    if days < 1:
        raise ValueError("dias deve ser >= 1")
    hf = _history_file()
    if not hf.exists():
        return {"ok": True, "removidos": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept, removed = [], 0
    for ln in hf.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
            dt = _parse_ts(e.get("ts"))
        except ValueError:
            removed += 1
            continue
        if dt and dt < cutoff:
            removed += 1
        else:
            kept.append(ln)
    tmp = hf.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    tmp.replace(hf)
    return {"ok": True, "removidos": removed}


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
            proj = h / "meu-proj"
            proj.mkdir()
            cfg = orq.load()
            cfg["projetos"] = {str(proj): {"ligado": True}}
            orq.save(cfg)

            # Fake Claude session with native reviewer
            cdir = h / ".claude" / "projects" / "meu-proj"
            cdir.mkdir(parents=True)
            now = datetime.now(timezone.utc)
            lines = [
                {"type": "user", "cwd": str(proj), "timestamp": (now - timedelta(minutes=5)).isoformat(), "message": {"role": "user", "content": "Criar tela de login"}},
                {"type": "assistant", "cwd": str(proj), "timestamp": (now - timedelta(minutes=3)).isoformat(), "message": {"role": "assistant", "model": "sonnet", "usage": {"input_tokens": 100, "output_tokens": 50}, "content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "python orq.py run test-runner pytest"}}]}},
                {"type": "assistant", "cwd": str(proj), "timestamp": (now - timedelta(minutes=1)).isoformat(), "message": {"role": "assistant", "model": "sonnet", "usage": {"input_tokens": 5000, "output_tokens": 300}, "content": [{"type": "tool_use", "id": "a1", "name": "Agent", "input": {"subagent_type": "test-runner", "description": "Rodar testes"}}]}},
            ]
            (cdir / "sess123.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

            # Fake Gemini history: one error (triggers fallback) + one old entry
            orq.HISTORY.write_text("\n".join([
                json.dumps({"ts": (now - timedelta(minutes=2)).isoformat(), "projeto": str(proj), "agente": "test-runner", "modelo": "gemini-4-hydrogen-medium", "duracao_s": 12.0, "entrada": 10000, "saida": 200, "status": "erro", "pedido": "pytest", "resposta": "falhou"}),
                json.dumps({"ts": (now - timedelta(days=45)).isoformat(), "projeto": str(proj), "agente": "explorer", "modelo": "gemini-4-hydrogen-low", "duracao_s": 20.0, "entrada": 5000, "saida": 100, "status": "ok", "pedido": "antigo", "resposta": "ok"}),
            ]) + "\n", encoding="utf-8")

            res = list_project(str(proj))
            assert res["placar"]["fallbacks"] == 1
            assert res["placar"]["tokensPoupados"] == 15300
            res7 = list_project(str(proj), days=7)
            assert res7["placar"]["tokensPoupados"] == 10200
            assert any("Fallback" in w for s in res["sessoes"] for w in s["warnings"])

            # Last used per agent
            lu = last_used()
            assert lu["test-runner"]["side"] == "claude"
            assert lu["explorer"]["side"] == "gemini"

            # Clean >30d
            cl = clean_old(30)
            assert cl["removidos"] == 1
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
        print("uso: python historico.py test")
