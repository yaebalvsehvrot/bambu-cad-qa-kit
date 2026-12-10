#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook handler для 3D-печати (.agents/hooks.json).

Обрабатывает два сценария:
  1. PostToolUse (call_mcp_tool / bambu_*):
     - Страхует автоматический учёт пластика на bambu_upload_file, bambu_slice_cli и bambu_start_print
       (работает мгновенно, даже до перезапуска MCP-сервера; защита от двойного списания встроена в filament_tracker).
  2. PostToolUse (write_file / edit_file) + Stop:
     - Запоминает файлы внутри репозитория, которые правил сам агент в текущей сессии.
     - На Stop проверяет, остались ли они незакоммиченными; если да — просит агента сделать осмысленный git commit
       с объяснением ПОЧЕМУ внесены изменения (чужие ручные правки в Obsidian никогда не трогает).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _touched_file_path(conv_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", conv_id or "default")[:64]
    return ROOT / ".git" / f"agent_touched_{safe}.json"


def _is_repo_tracked_candidate(abs_path: str) -> str | None:
    """Возвращает относительный путь внутри репозитория, если файл не в .gitignore."""
    if not abs_path:
        return None
    try:
        p = Path(abs_path).resolve()
        rel = p.relative_to(ROOT.resolve())
    except Exception:
        return None

    rel_str = str(rel)
    if rel_str.startswith(".git/") or rel_str == ".git":
        return None

    # Ignore files matched by .gitignore
    chk = subprocess.run(
        ["git", "check-ignore", "-q", "--", rel_str],
        cwd=str(ROOT),
        capture_output=True,
    )
    if chk.returncode == 0:
        return None
    return rel_str


def _record_touched_file(conv_id: str, rel_path: str):
    state_path = _touched_file_path(conv_id)
    if not state_path.parent.exists():
        return
    items = []
    if state_path.exists():
        try:
            items = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            items = []
    if rel_path not in items:
        items.append(rel_path)
        state_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def _handle_bambu_post_tool(tool_call: dict):
    import filament_tracker

    raw_name = tool_call.get("name", "")
    raw_args = tool_call.get("args") or {}
    call_id = tool_call.get("id")

    if raw_name == "call_mcp_tool":
        if raw_args.get("ServerName") != "bambu-p1s":
            return
        tname = raw_args.get("ToolName", "")
        targs = raw_args.get("Arguments") or {}
    elif raw_name.startswith("bambu_"):
        tname = raw_name
        targs = raw_args
    else:
        return

    if tname == "bambu_upload_file":
        local_path = targs.get("local_path")
        remote_name = targs.get("remote_name") or (os.path.basename(local_path) if local_path else "")
        if local_path and os.path.isfile(local_path):
            filament_tracker.index_3mf(local_path, remote_name=remote_name)

    elif tname == "bambu_slice_cli":
        out_dir = targs.get("output_dir")
        out_name = targs.get("output_name")
        if out_dir and out_name:
            full = os.path.join(out_dir, out_name)
            if os.path.isfile(full):
                filament_tracker.index_3mf(full)

    elif tname == "bambu_start_print":
        filename = targs.get("filename")
        if filename:
            if filament_tracker.is_observer_alive():
                filament_tracker.save_ams_mapping_hint(
                    filename=filename,
                    plate=targs.get("plate", 1),
                    use_ams=targs.get("use_ams", True),
                    ams_mapping=targs.get("ams_mapping"),
                )
            else:
                filament_tracker.record_print_start(
                    filename=filename,
                    plate=targs.get("plate", 1),
                    use_ams=targs.get("use_ams", True),
                    ams_mapping=targs.get("ams_mapping"),
                    source="agy_hook",
                    idempotency_key=call_id,
                    auto_commit=True,
                )


def _handle_stop(payload: dict) -> dict:
    conv_id = payload.get("conversationId", "")
    state_path = _touched_file_path(conv_id)
    if not state_path.exists():
        return {}

    try:
        touched = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        touched = []

    # Всегда чистим флаг, чтобы никогда не уйти в бесконечный цикл
    try:
        state_path.unlink(missing_ok=True)
    except OSError:
        pass

    if payload.get("continuationActive"):
        return {}
    if payload.get("terminationReason") not in ("NO_TOOL_CALL", "", None):
        return {}
    if not touched or not (ROOT / ".git").exists():
        return {}

    res = subprocess.run(
        ["git", "status", "--porcelain", "--", *touched],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    dirty_lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if not dirty_lines:
        return {}

    files_preview = ", ".join(dirty_lines[:8])
    if len(dirty_lines) > 8:
        files_preview += f" и ещё {len(dirty_lines) - 8}"

    return {
        "decision": "continue",
        "reason": (
            f"В репозитории остались незакоммиченные файлы после твоих правок ({files_preview}). "
            f"Закоммить их с коротким осмысленным сообщением на русском, объясняющим ПОЧЕМУ внесены изменения "
            f"(например: 'models: ...', 'profiles: ...', 'inventory: ...')."
        ),
    }


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        print("{}")
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("{}")
        return

    event = payload.get("hookEventName", "")

    if event == "PostToolUse":
        if not payload.get("error"):
            tc = payload.get("toolCall") or {}
            tname = tc.get("name", "")
            targs = tc.get("args") or {}
            try:
                if tname in ("call_mcp_tool",) or tname.startswith("bambu_"):
                    _handle_bambu_post_tool(tc)
                elif tname in ("write_file", "edit_file"):
                    path = targs.get("Path") or targs.get("path") or ""
                    rel = _is_repo_tracked_candidate(path)
                    if rel:
                        _record_touched_file(payload.get("conversationId", ""), rel)
            except Exception:
                # Никогда не ломаем выполнение агента из-за ошибки хука
                pass
        print("{}")
        return

    if event == "Stop":
        try:
            out = _handle_stop(payload)
        except Exception:
            out = {}
        print(json.dumps(out, ensure_ascii=False))
        return

    print("{}")


if __name__ == "__main__":
    main()
