"""Автономная проверка backend-логики (без реальных API-вызовов и без запуска браузеров).

Запуск:  python self_test.py
Покрывает: журнал/хранилище/настройки/ключ API, пересылаемую лицензию, реестр плагинов,
файловые операции и брокер разрешений (внутри/вне рабочей папки), вердикт оркестратора,
режимы 1/2/3 агента с доработкой, остановку задачи.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import api, core, pipeline, plugins  # noqa: E402


class FakeItem:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def model_dump(self, exclude_none=False):
        return {k: v for k, v in self.__dict__.items() if not (exclude_none and v is None)}


class FakeResponse:
    def __init__(self, items, text=""):
        self.id = "resp_fake"
        self.status = "completed"
        self.output = items
        self.output_text = text
        self.model = "fake/model"
        self.usage = None


def message_item(text):
    return FakeItem(type="message", role="assistant", status="completed",
                    content=[FakeItem(type="output_text", text=text)])


def drain(events):
    collected = {}
    finished = None
    while not events.empty():
        kind, payload = events.get_nowait()
        if kind == "finished":
            finished = payload
        collected.setdefault(kind, []).append(payload)
    return collected, finished


def run() -> None:
    tmp = Path(tempfile.mkdtemp())
    core.LOG_DIR = tmp / "logs"
    core.setup_logging()

    record = logging.LogRecord("t", logging.INFO, "self_test.py", 1, "key pplx-abcdef1234567890 end", (), None)
    core._SecretRedactFilter().filter(record)
    assert "pplx-" not in record.getMessage()
    print("T1 редакция ключей в журнале: OK")

    vault = core.SecureVault(tmp / "v.vault", "test")
    vault.write({"a": 1})
    assert vault.read() == {"a": 1}
    (tmp / "v.vault").write_bytes(b"garbage")
    try:
        vault.read()
        raise AssertionError("повреждённое хранилище должно вызывать VaultError")
    except core.VaultError:
        pass
    print("T2 защищённое хранилище: OK")

    settings = core.SettingsStore(tmp / "settings.json")
    settings.values["agent_effort"] = "high"
    settings.save()
    reloaded = core.SettingsStore(tmp / "settings.json")
    assert reloaded.values["agent_effort"] == "high"
    assert set(reloaded.values["browser_driver_paths"]) == set(core.BROWSER_NAMES)
    assert reloaded.values["run_mode"] in core.RUN_MODES
    (tmp / "settings.json").write_text("{broken", encoding="utf-8")
    assert core.SettingsStore(tmp / "settings.json").values["agent_effort"] == "medium"
    print("T3 настройки (включая браузеры/режим) и восстановление: OK")

    os.environ["PERPLEXITY_API_KEY"] = "pplx-test-key-123456"
    assert core.resolve_api_key() == "pplx-test-key-123456" and core.api_key_source() == "env"
    del os.environ["PERPLEXITY_API_KEY"]
    core.SECRET_VAULT_PATH = tmp / "secret.vault"
    core.save_api_key("pplx-stored-987654")
    assert core.resolve_api_key() == "pplx-stored-987654" and core.api_key_source() == "vault"
    print("T4 API-ключ (приоритет окружения + хранилище): OK")

    developer = core.LicenseManager(tmp / "dev.vault")
    assert developer.developer_login("rex747", "123")
    assert not developer.developer_login("rex747", "wrong")
    key = developer.generate_key(5)
    assert len(key) == 6 and key.isdigit()
    tester = core.LicenseManager(tmp / "tester.vault")
    assert tester.activate(key).ok
    tester._data["active"]["expires_at"] -= 8 * 86400
    assert tester.status().code == "expired"
    try:
        tester.activate(key)
        raise AssertionError("переиспользование ключа должно быть запрещено")
    except core.LicenseError:
        pass
    key2 = developer.generate_key(3)
    assert tester.activate(key2).ok
    tester._data["last_seen"] = time.time() + 10000
    assert tester.status().code == "clock"
    tester._data["last_seen"] = time.time()
    tester.revoke_key(key2)
    assert tester.status().code == "revoked"
    print("T5 пересылаемая лицензия (другой ПК, срок, однократность, часы, отзыв): OK")

    plugins.USER_PLUGINS_DIR = tmp / "plugins_user"
    registry = plugins.PluginRegistry()
    specs = registry.build_tool_specs(["web_search"], ["autocad", "local_files", "browsers"])
    names = {s.get("name") for s in specs if s["type"] == "function"}
    assert {"autocad_draw", "write_text_file", "read_text_file", "list_directory", "copy_file", "delete_file",
            "browser_open", "browser_extract", "browser_click", "browser_close"} <= names
    print("T6 реестр плагинов (файлы+браузеры+AutoCAD): OK")

    # --- файловые операции и брокер разрешений ---
    task_dir = tmp / "task"; task_dir.mkdir()
    work_dir = tmp / "work"; work_dir.mkdir()
    events = queue.Queue()
    stop = threading.Event()
    broker = pipeline.PermissionBroker(events, stop, [task_dir, work_dir])
    ctx = plugins.PluginContext(task_dir=task_dir, revision_tag="r1", work_dir=work_dir, broker=broker, stop_event=stop)
    inside = registry.execute_function("write_text_file", {"path": "in.txt", "content": "привет"}, ctx)
    assert inside["ok"] and (work_dir / "in.txt").read_text(encoding="utf-8") == "привет"
    read_back = registry.execute_function("read_text_file", {"path": "in.txt"}, ctx)
    assert read_back["ok"] and read_back["content"] == "привет"
    assert registry.execute_function("list_directory", {"path": "."}, ctx)["ok"]
    outside_path = str(tmp / "outside.txt")
    denied_result = {}
    def deny_worker():
        kind, request = events.get(timeout=10)
        assert kind == "permission"
        request.respond("deny")
    threading.Thread(target=deny_worker, daemon=True).start()
    denied_result = registry.execute_function("write_text_file", {"path": outside_path, "content": "x"}, ctx)
    assert not denied_result["ok"] and not Path(outside_path).exists()
    def allow_worker():
        kind, request = events.get(timeout=10)
        request.respond("allow")
    threading.Thread(target=allow_worker, daemon=True).start()
    allowed = registry.execute_function("write_text_file", {"path": outside_path, "content": "x"}, ctx)
    assert allowed["ok"] and Path(outside_path).exists()
    def allow_all_worker():
        kind, request = events.get(timeout=10)
        request.respond("allow_all")
    threading.Thread(target=allow_all_worker, daemon=True).start()
    assert registry.execute_function("write_text_file", {"path": str(tmp / "outside2.txt"), "content": "y"}, ctx)["ok"]
    assert registry.execute_function("write_text_file", {"path": str(tmp / "outside3.txt"), "content": "z"}, ctx)["ok"]
    assert events.empty()
    assert registry.execute_function("copy_file", {"source": "in.txt", "destination": "copy.txt"}, ctx)["ok"]
    assert registry.execute_function("delete_file", {"path": "copy.txt"}, ctx)["ok"]
    traversal = registry.execute_function("read_text_file", {"path": "../../etc/passwd"}, ctx)
    assert not traversal["ok"]
    print("T7 файлы: внутри свободно, вне — запрос разрешения (запрет/разрешить/разрешить все): OK")

    # --- браузер: валидация без запуска реального браузера ---
    bad_browser = registry.execute_function("browser_open", {"browser": "chrome", "url": "https://example.com"}, ctx)
    assert not bad_browser["ok"]
    bad_url = registry.execute_function("browser_open", {"browser": "edge", "url": "ftp://example.com"}, ctx)
    assert not bad_url["ok"]
    no_session = registry.execute_function("browser_extract", {}, ctx)
    assert not no_session["ok"]
    print("T8 браузер: валидация аргументов и отсутствие сессии (без запуска браузера): OK")

    class FakeGateway:
        def __init__(self, replies):
            self.replies = list(replies)

        def orchestrator_chat(self, model, messages, response_format=None, max_completion_tokens=3000):
            return self.replies.pop(0)

        def agent_create(self, **kwargs):
            return self.replies.pop(0)

    good = json.dumps({"accepted": False, "summary": "s",
                       "errors": [{"severity": "major", "description": "d", "fix_instruction": "f"}]})
    verdict = api.request_verdict(FakeGateway([good]), "orchestrator", "perplexity/kimi-k3", "", "p")
    assert verdict["accepted"] is False and verdict["errors"][0]["severity"] == "major"
    try:
        api.request_verdict(FakeGateway(["not json"]), "orchestrator", "m", "", "p")
        raise AssertionError("некорректный JSON должен вызывать ApiError")
    except api.ApiError:
        pass
    print("T9 разбор вердикта оркестратора: OK")

    os.environ["PERPLEXITY_API_KEY"] = "pplx-test-key-123456"
    base_snapshot = dict(core.DEFAULT_SETTINGS)
    base_snapshot.update({"workspace_dir": str(tmp / "ws"), "work_dir": str(work_dir),
                          "enabled_server_tools": ["web_search"], "enabled_local_plugins": ["local_files"],
                          "max_review_rounds": 3, "orchestrator_backend": "orchestrator"})
    fc = FakeItem(type="function_call", id="fc_1", call_id="call_1", name="save_text_file",
                  arguments=json.dumps({"file_name": "result.txt", "content": "итог"}), status="completed")

    class ScriptedGateway:
        instances = []
        def __init__(self, api_key, timeout):
            self.agent_calls = []
            self.verdict_calls = 0
            self.script = list(self.SCRIPT)
            self.verdicts = list(self.VERDICTS)
            ScriptedGateway.instances.append(self)
        def agent_create(self, **kwargs):
            self.agent_calls.append(kwargs)
            return self.script.pop(0)
        def orchestrator_chat(self, model, messages, response_format=None, max_completion_tokens=3000):
            self.verdict_calls += 1
            return self.verdicts.pop(0)

    reject = json.dumps({"accepted": False, "summary": "неполно",
                         "errors": [{"severity": "major", "description": "Нет расчёта", "fix_instruction": "Добавь расчёт"}]})
    accept = json.dumps({"accepted": True, "summary": "OK", "errors": []})

    # single
    class SingleGateway(ScriptedGateway):
        SCRIPT = [FakeResponse([fc]), FakeResponse([message_item("Отчёт")], text="Отчёт")]
        VERDICTS = []
    pipeline.PerplexityGateway = SingleGateway
    req = pipeline.TaskRequest("Задача", "Критерий", "drawing.dwg", dict(base_snapshot), mode="single", work_dir=str(work_dir))
    ev = queue.Queue()
    p = pipeline.TaskPipeline(req, registry, ev); p.start(); p.join(timeout=30)
    assert not p.is_alive()
    collected, finished = drain(ev)
    assert finished and finished[0] == "single_done", finished
    inst = SingleGateway.instances[-1]
    assert inst.verdict_calls == 0 and len(inst.agent_calls) == 2
    td = Path(collected["task_dir"][0])
    assert (td / "report_single.md").exists() and (td / "result.txt").exists()
    print("T10 режим 1 агент (без оркестратора): OK")

    # duo
    class DuoGateway(ScriptedGateway):
        SCRIPT = [FakeResponse([message_item("Исследование")], text="Исследование"),
                  FakeResponse([fc]),
                  FakeResponse([message_item("Отчёт v1")], text="Отчёт v1"),
                  FakeResponse([message_item("Отчёт v2")], text="Отчёт v2")]
        VERDICTS = [reject, accept]
    pipeline.PerplexityGateway = DuoGateway
    req = pipeline.TaskRequest("Задача", "Критерий", "drawing.dwg", dict(base_snapshot), mode="duo", work_dir=str(work_dir))
    ev = queue.Queue()
    p = pipeline.TaskPipeline(req, registry, ev); p.start(); p.join(timeout=30)
    assert not p.is_alive()
    collected, finished = drain(ev)
    assert finished and finished[0] == "accepted", finished
    inst = DuoGateway.instances[-1]
    assert inst.verdict_calls == 2 and len(inst.agent_calls) == 4
    td = Path(collected["task_dir"][0])
    for name in ("agent_1_report.md", "agent_2_report.md", "revision_2_executor.md",
                 "verdict_round1.json", "verdict_round2.json", "summary.json"):
        assert (td / name).exists(), name
    summary = json.loads((td / "summary.json").read_text(encoding="utf-8"))
    assert summary["mode"] == "duo" and summary["rounds_used"] == 2
    print("T11 режим 2 агента + оркестратор (отклонение -> доработка -> принятие): OK")

    # trio
    class TrioGateway(ScriptedGateway):
        SCRIPT = [FakeResponse([message_item("Исследование")], text="Исследование"),
                  FakeResponse([message_item("Исполнение")], text="Исполнение"),
                  FakeResponse([message_item("Контроль")], text="Контроль"),
                  FakeResponse([message_item("Доработка")], text="Доработка"),
                  FakeResponse([message_item("Перепроверка")], text="Перепроверка")]
        VERDICTS = [reject, accept]
    pipeline.PerplexityGateway = TrioGateway
    req = pipeline.TaskRequest("Задача", "Критерий", "drawing.dwg", dict(base_snapshot), mode="trio", work_dir=str(work_dir))
    ev = queue.Queue()
    p = pipeline.TaskPipeline(req, registry, ev); p.start(); p.join(timeout=30)
    assert not p.is_alive()
    collected, finished = drain(ev)
    assert finished and finished[0] == "accepted", finished
    inst = TrioGateway.instances[-1]
    assert inst.verdict_calls == 2 and len(inst.agent_calls) == 5
    td = Path(collected["task_dir"][0])
    assert (td / "agent_3_report.md").exists() and (td / "revision_2_controller.md").exists()
    print("T12 режим 3 агента + оркестратор: OK")

    # stop
    pipeline.PerplexityGateway = DuoGateway
    ev = queue.Queue()
    p = pipeline.TaskPipeline(req, registry, ev)
    p.request_stop(); p.start(); p.join(timeout=10)
    _, finished = drain(ev)
    assert finished and finished[0] == "stopped"
    print("T13 остановка задачи: OK")
    print("\nВСЕ ПРОВЕРКИ BACKEND ПРОЙДЕНЫ")


if __name__ == "__main__":
    run()
