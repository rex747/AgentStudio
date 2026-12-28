"""Конвейер выполнения задач: режимы 1 / 2 / 3 агента + оркестратор.

Транспорт — универсальный OpenAI-совместимый chat.completions (LLMGateway):
- один ход агента = последовательность вызовов chat.completions с tools
  (assistant.tool_calls → локальное исполнение → role=tool → следующий шаг),
- финальный ответ агента — текстовое сообщение без tool_calls.

Оркестратор проверяет итог через отдельный LLMGateway (провайдер/модель
оркестратора могут отличаться от агентских). Локальные операции вне рабочей
папки проходят через PermissionBroker; запуск приложений — только из белого
списка PluginContext.allowed_applications. Настройки поиска (search_backend,
search_proxy) передаются в PluginContext.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .api import ApiError, LLMGateway, request_verdict
from .core import PROVIDERS, RUN_MODES, AppError, logger, resolve_api_key
from .plugins import PluginContext, PluginRegistry, describe_arguments


BASE_AGENT_RULES = (
    "Ты — AI-агент, работающий на локальном компьютере пользователя (Windows). "
    "В твоём распоряжении локальные функции (tools): файловые операции, браузеры, "
    "веб-поиск (web_search), загрузка URL (fetch_url), AutoCAD, запуск разрешённых приложений. "
    "Правила:\n"
    "1) ФАЙЛЫ: рабочая папка пользователя указана в задаче; внутри неё и внутри папки "
    "задачи работай свободно. Любая операция ВНЕ этих папок вызовет запрос разрешения; "
    "если пришёл отказ (ok=false) — НЕ пытайся обойти его, адаптируй план.\n"
    "2) ВЕБ: для поиска — web_search; для чтения конкретного URL — fetch_url; для сложных "
    "страниц (JS, антибот) — browser_open/browser_extract/browser_click/browser_close. "
    "Переходи по ссылкам из browser_extract.\n"
    "3) ЧЕРТЕЖИ: при необходимости строй через autocad_draw (полный набор действий за вызов).\n"
    "4) ПРИЛОЖЕНИЯ: app_list_allowed — узнать белый список; app_launch — запустить только "
    "разрешённое приложение с аргументами; при необходимости wait_seconds и capture_output.\n"
    "5) Проверяй результат каждого локального вызова: если ok=false — исправь аргументы или "
    "смени подход.\n"
    "6) Финальный ответ — подробный отчёт на русском в Markdown: что сделано, как выполнен "
    "каждый критерий приёмки, список реальных сохранённых файлов с полными путями (только "
    "из результатов функций, не выдумывай), извлечённые данные/таблицы, расчёты, ограничения. "
    "Источники отмечай маркерами [n]."
)

ROLE_SINGLE = "Режим: ОДИН агент. Выполни задачу полностью самостоятельно, без оркестратора."
ROLE_RESEARCHER = (
    "Режим: АГЕНТ 1 — ИССЛЕДОВАТЕЛЬ. Собери факты через web_search, fetch_url и браузеры "
    "(browser_open/browser_extract). НЕ создавай итоговые файлы и чертежи. Верни подробный "
    "исследовательский отчёт: данные, таблицы, ссылки, выводы — он будет передан Исполнителю."
)
ROLE_EXECUTOR = (
    "Режим: АГЕНТ 2 — ИСПОЛНИТЕЛЬ. Опираясь на отчёт Исследователя (если передан), выполни "
    "практическую часть: файлы в рабочей папке, чертежи AutoCAD, извлечение данных из браузеров, "
    "запуск разрешённых приложений. Сохрани артефакты и верни итоговый отчёт."
)
ROLE_CONTROLLER = (
    "Режим: АГЕНТ 3 — КОНТРОЛЁР. Проверь отчёт Исполнителя по каждому критерию приёмки; при "
    "необходимости дополни или исправь результат через доступные инструменты и улучши итоговый "
    "отчёт. Верни финальный отчёт."
)

_MAX_TOOL_ROUNDS_HARD_CAP = 50
_REPORT_CHAR_LIMIT = 24_000
_TRANSCRIPT_RESULT_LIMIT = 4_000
_TRANSCRIPT_ARGUMENTS_LIMIT = 1_500
_PERMISSION_WAIT_SECONDS = 600
_AGENT_MAX_TOKENS = 6_000


class _StoppedError(Exception):
    """Внутренний сигнал остановки задачи пользователем или блокировкой лицензии."""


class PermissionRequest:
    """Запрос пользователю на операцию вне рабочей папки."""

    def __init__(self, operation, path):
        self.operation = operation
        self.path = path
        self.choice = "deny"
        self._event = threading.Event()

    def respond(self, choice):
        self.choice = choice if choice in ("allow", "allow_all", "deny") else "deny"
        self._event.set()

    def wait(self, stop_event, timeout=_PERMISSION_WAIT_SECONDS):
        deadline = time.monotonic() + timeout
        while not self._event.is_set():
            if stop_event is not None and stop_event.is_set():
                return "deny"
            if time.monotonic() > deadline:
                return "deny"
            self._event.wait(0.2)
        return self.choice


class PermissionBroker:
    """Пропускает операции внутри рабочих папок; вне их — спрашивает пользователя."""

    def __init__(self, events, stop_event, roots):
        self._events = events
        self._stop_event = stop_event
        self._roots = []
        for root in roots:
            resolved = Path(root).resolve()
            if resolved not in self._roots:
                self._roots.append(resolved)
        self._allow_all = False

    def check(self, operation, path):
        resolved = Path(path).resolve()
        for root in self._roots:
            if resolved.is_relative_to(root):
                return True, "в рабочей папке"
        if self._allow_all:
            logger().info("Разрешено пользователем (все запросы вне папки): %s %s",
                          operation, resolved)
            return True, "разрешено пользователем для всех запросов вне папки"
        request = PermissionRequest(operation, str(resolved))
        logger().info("Запрос разрешения пользователю: %s %s", operation, resolved)
        self._events.put(("permission", request))
        choice = request.wait(self._stop_event)
        if choice == "allow_all":
            self._allow_all = True
            logger().info("Пользователь разрешил ВСЕ операции вне папки до конца задачи")
            return True, "разрешено пользователем (все запросы вне папки)"
        if choice == "allow":
            logger().info("Пользователь разрешил однократно: %s %s", operation, resolved)
            return True, "разрешено пользователем однократно"
        logger().warning("Пользователь запретил (или таймаут): %s %s", operation, resolved)
        return False, "Отказано пользователем (или истёк срок ожидания). Работа вне папки не разрешена."


@dataclass
class TaskRequest:
    task_text: str
    criteria_text: str
    drawing_file_name: str
    settings_snapshot: dict
    mode: str = "duo"
    work_dir: str = ""


def _resolve_agent_model(settings):
    model = (settings.get("agent_model") or "").strip()
    if model:
        return model
    provider = settings.get("provider", "openai")
    cfg = PROVIDERS.get(provider) or {}
    default = (cfg.get("default_model") or "").strip()
    if not default:
        raise AppError(
            f"Не задана модель агента, и у провайдера '{provider}' нет модели по умолчанию. "
            f"Откройте «Настройки» и укажите модель."
        )
    return default


def _resolve_orchestrator_model(settings):
    model = (settings.get("orchestrator_model") or "").strip()
    if model:
        return model
    provider = settings.get("orchestrator_provider") or settings.get("provider", "openai")
    cfg = PROVIDERS.get(provider) or {}
    default = (cfg.get("default_model") or "").strip()
    if not default:
        raise AppError(
            f"Не задана модель оркестратора, и у провайдера '{provider}' нет модели по умолчанию."
        )
    return default


class TaskPipeline(threading.Thread):
    """Фоновый поток выполнения задачи; общение с интерфейсом — через очередь событий."""

    def __init__(self, request: TaskRequest, registry: PluginRegistry, events):
        super().__init__(name="TaskPipeline", daemon=True)
        self._request = request
        self._registry = registry
        self._events = events
        self._stop_event = threading.Event()
        self._source_urls = set()

    def request_stop(self):
        logger().info("Получен запрос на остановку задачи")
        self._stop_event.set()

    def _emit(self, kind, payload):
        self._events.put((kind, payload))

    def _log_line(self, text):
        logger().info(text)
        self._emit("log", text)

    def _check_stop(self):
        if self._stop_event.is_set():
            raise _StoppedError()

    def run(self):
        try:
            self._run_inner()
        except _StoppedError:
            self._log_line("Задача остановлена (пользователем или блокировкой лицензии)")
            self._emit("finished", ("stopped", "Задача остановлена."))
        except AppError as exc:
            logger().error("Задача завершилась ошибкой: %s", exc)
            self._emit("finished", ("error", str(exc)))
        except Exception as exc:
            logger().exception("Непредвиденная ошибка конвейера задачи")
            self._emit("finished", ("error", f"Непредвиденная ошибка: {exc}"))
        finally:
            self._registry.cleanup()

    def _make_context(self, task_dir, work_dir, broker, settings, tag):
        return PluginContext(
            task_dir=task_dir,
            revision_tag=tag,
            work_dir=work_dir,
            broker=broker,
            stop_event=self._stop_event,
            browser_driver_paths=settings.get("browser_driver_paths") or {},
            allowed_applications=settings.get("allowed_applications") or {},
            search_backend=settings.get("search_backend") or "auto",
            search_proxy=settings.get("search_proxy") or "",
        )

    def _build_gateways(self, settings):
        timeout = int(settings.get("request_timeout_seconds", 1500))
        agent_provider = settings.get("provider", "openai")
        agent_key = resolve_api_key(agent_provider)
        needs_key = (PROVIDERS.get(agent_provider) or {}).get("needs_key", True)
        if needs_key and not agent_key:
            provider_title = (PROVIDERS.get(agent_provider) or {}).get("title", agent_provider)
            raise AppError(
                f"Не задан API-ключ провайдера «{provider_title}». "
                f"Откройте «Настройки» и сохраните ключ."
            )
        custom_base = settings.get("custom_base_url", "") if agent_provider == "custom" else ""
        agent_gateway = LLMGateway(agent_provider, agent_key, timeout, custom_base)

        orch_provider = settings.get("orchestrator_provider") or agent_provider
        if orch_provider == agent_provider:
            orchestrator_gateway = agent_gateway
        else:
            orch_key = resolve_api_key(orch_provider)
            orch_needs = (PROVIDERS.get(orch_provider) or {}).get("needs_key", True)
            if orch_needs and not orch_key:
                orch_title = (PROVIDERS.get(orch_provider) or {}).get("title", orch_provider)
                raise AppError(
                    f"Не задан API-ключ провайдера оркестратора «{orch_title}»."
                )
            orch_base = settings.get("custom_base_url", "") if orch_provider == "custom" else ""
            orchestrator_gateway = LLMGateway(orch_provider, orch_key, timeout, orch_base)
        return agent_gateway, orchestrator_gateway

    def _run_inner(self):
        settings = self._request.settings_snapshot
        mode = self._request.mode if self._request.mode in RUN_MODES else "duo"
        workspace_dir = Path(settings["workspace_dir"])
        workspace_dir.mkdir(parents=True, exist_ok=True)
        task_dir = workspace_dir / f"task_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        task_dir.mkdir(parents=True, exist_ok=True)
        work_dir = Path(
            self._request.work_dir or settings.get("work_dir") or str(workspace_dir)
        ).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        broker = PermissionBroker(self._events, self._stop_event, [task_dir, work_dir])
        self._emit("task_dir", str(task_dir))
        self._log_line(f"Папка задачи: {task_dir}")
        self._log_line(f"Рабочая папка агентов: {work_dir} (вне её — только с разрешения пользователя)")

        agent_gateway, orchestrator_gateway = self._build_gateways(settings)
        agent_provider = settings.get("provider", "openai")
        agent_model = _resolve_agent_model(settings)
        orchestrator_provider = settings.get("orchestrator_provider") or agent_provider
        orchestrator_model = _resolve_orchestrator_model(settings) if mode != "single" else ""

        tool_specs = self._registry.build_tool_specs(
            settings.get("enabled_server_tools") or [],
            settings.get("enabled_local_plugins") or [],
        )
        enabled_plugins = settings.get("enabled_local_plugins") or []
        self._log_line(
            f"Инструментов подключено: {len(tool_specs)} "
            f"(локальные плагины: {', '.join(enabled_plugins) or 'нет'})"
        )
        self._log_line(
            f"Агент: провайдер={agent_provider}, модель={agent_model}; "
            f"оркестратор: провайдер={orchestrator_provider}, "
            f"модель={orchestrator_model or '— (режим single)'}"
        )
        self._log_line(
            f"Поиск: backend={settings.get('search_backend') or 'auto'}, "
            f"прокси={'задан' if (settings.get('search_proxy') or '').strip() else 'нет'}"
        )

        max_tool_rounds = min(
            max(1, int(settings.get("agent_max_steps", 12))),
            _MAX_TOOL_ROUNDS_HARD_CAP,
        )
        criteria_text = (
            self._request.criteria_text.strip()
            or "Критерии не заданы — примени полноту, точность и здравый смысл."
        )
        base_prompt = (
            f"ЗАДАЧА:\n{self._request.task_text.strip()}\n\n"
            f"КРИТЕРИИ ПРИЁМКИ:\n{criteria_text}\n\n"
            f"РАБОЧАЯ ПАПКА (файлы внутри свободны, вне — с разрешения): {work_dir}\n"
            f"Имя файла чертежа, если нужен: "
            f"{self._request.drawing_file_name.strip() or 'drawing.dwg'}\n"
            "Артефакты задачи сохраняются в папке задачи автоматически."
        )

        transcript = []
        sources = []
        verdicts = []
        agent_reports = []
        total_rounds = max(1, int(settings.get("max_review_rounds", 3)))
        self._emit("mode", mode)

        if mode == "single":
            self._check_stop()
            self._emit("agent", "Агент (одиночный режим)")
            self._log_line("Режим: 1 агент, без оркестратора")
            messages = [
                {"role": "system", "content": BASE_AGENT_RULES},
                {"role": "user", "content": base_prompt + "\n\n" + ROLE_SINGLE},
            ]
            context = self._make_context(task_dir, work_dir, broker, settings, "r1")
            final_report = self._agent_turn(
                messages, tool_specs, agent_gateway, agent_model, max_tool_rounds,
                context, "Агент", transcript, sources,
            )
            if not final_report.strip():
                raise ApiError("Агент вернул пустой итоговый отчёт")
            agent_reports.append({"agent": "Агент", "report": final_report})
            (task_dir / "report_single.md").write_text(final_report, encoding="utf-8")
            self._emit("report", final_report)
            summary = {
                "status": "single_done", "mode": mode, "rounds_used": 0,
                "task": self._request.task_text, "criteria": criteria_text,
                "task_dir": str(task_dir), "work_dir": str(work_dir),
                "agent_provider": agent_provider, "agent_model": agent_model,
                "agent_reports": agent_reports, "verdicts": verdicts,
                "sources": sources, "local_calls": len(transcript),
            }
            self._save_common(task_dir, summary, transcript, sources)
            self._emit(
                "finished",
                ("single_done",
                 f"Задача выполнена одним агентом (без оркестратора). Результаты: {task_dir}")
            )
            return

        stages = [
            ("Агент 1 · Исследователь", ROLE_RESEARCHER),
            ("Агент 2 · Исполнитель", ROLE_EXECUTOR),
        ]
        if mode == "trio":
            stages.append(("Агент 3 · Контролёр", ROLE_CONTROLLER))
        self._log_line(f"Режим: {len(stages)} агента + оркестратор")

        conversations = {}
        previous_report = ""
        for stage_index, (label, role_prompt) in enumerate(stages, start=1):
            self._check_stop()
            self._emit("agent", label)
            self._log_line(f"{label} приступил к работе")
            seed = base_prompt + "\n\n" + role_prompt
            if previous_report:
                seed += "\n\nОТЧЁТ ПРЕДЫДУЩЕГО АГЕНТА:\n" + previous_report[:_REPORT_CHAR_LIMIT]
            messages = [
                {"role": "system", "content": BASE_AGENT_RULES},
                {"role": "user", "content": seed},
            ]
            conversations[label] = messages
            context = self._make_context(task_dir, work_dir, broker, settings, f"s{stage_index}")
            report = self._agent_turn(
                messages, tool_specs, agent_gateway, agent_model, max_tool_rounds,
                context, label, transcript, sources,
            )
            if not report.strip():
                raise ApiError(f"{label} вернул пустой отчёт")
            agent_reports.append({"agent": label, "report": report})
            (task_dir / f"agent_{stage_index}_report.md").write_text(report, encoding="utf-8")
            self._emit("report", report)
            previous_report = report

        final_report = previous_report
        executor_label = stages[1][0]
        controller_label = stages[2][0] if mode == "trio" else None
        accepted = False

        for round_number in range(1, total_rounds + 1):
            self._check_stop()
            self._emit("stage",
                       f"Раунд {round_number}/{total_rounds}: оркестратор проверяет результат…")
            self._log_line("Оркестратор проверяет работу агентов по критериям приёмки")
            payload = self._verdict_payload(mode, final_report, agent_reports, transcript, sources)
            verdict = request_verdict(orchestrator_gateway, orchestrator_model, payload)
            verdict["round"] = round_number
            verdicts.append(verdict)
            self._emit("verdict", verdict)
            (task_dir / f"verdict_round{round_number}.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")

            if verdict["accepted"]:
                accepted = True
                self._log_line(
                    f"Оркестратор ПРИНЯЛ работу на раунде {round_number}: {verdict['summary']}")
                break

            self._log_line(
                f"Оркестратор ОТКЛОНИЛ работу: замечаний — {len(verdict['errors'])}")
            if round_number >= total_rounds:
                self._log_line("Лимит раундов доработки исчерпан — работа не принята оркестратором")
                break

            error_lines = "\n".join(
                f"- [{e['severity']}] {e['description']} → ИСПРАВЛЕНИЕ: {e['fix_instruction']}"
                for e in verdict["errors"]
            )
            correction = (
                "Оркестратор отклонил работу. Исправь ВСЕ перечисленные ошибки и выполни задачу "
                "заново. Если ошибки в чертеже — вызови autocad_draw повторно с полным набором "
                "действий. Если нужен другой файл или приложение — используй соответствующий "
                "плагин. После исправления снова дай итоговый отчёт.\n\n"
                "ЗАМЕЧАНИЯ ОРКЕСТРАТОРА:\n" + error_lines
            )
            self._emit("agent", executor_label + " (доработка)")
            executor_messages = conversations[executor_label]
            executor_messages.append({"role": "user", "content": correction})
            context = self._make_context(
                task_dir, work_dir, broker, settings, f"r{round_number + 1}")
            executor_report = self._agent_turn(
                executor_messages, tool_specs, agent_gateway, agent_model, max_tool_rounds,
                context, executor_label, transcript, sources,
            )
            if not executor_report.strip():
                raise ApiError("Исполнитель вернул пустой отчёт при доработке")
            agent_reports.append(
                {"agent": executor_label + " (доработка)", "report": executor_report})
            (task_dir / f"revision_{round_number + 1}_executor.md").write_text(
                executor_report, encoding="utf-8")
            self._emit("report", executor_report)
            final_report = executor_report

            if controller_label:
                self._check_stop()
                self._emit("agent", controller_label + " (перепроверка)")
                controller_messages = conversations[controller_label]
                controller_messages.append({
                    "role": "user",
                    "content": (
                        "Исполнитель доработал работу по замечаниям оркестратора. Проверь "
                        "обновлённый отчёт по критериям и при необходимости исправь через "
                        "инструменты. Верни финальный отчёт.\n\n"
                        "ОБНОВЛЁННЫЙ ОТЧЁТ ИСПОЛНИТЕЛЯ:\n"
                        + executor_report[:_REPORT_CHAR_LIMIT]
                    ),
                })
                context = self._make_context(
                    task_dir, work_dir, broker, settings, f"r{round_number + 1}c")
                controller_report = self._agent_turn(
                    controller_messages, tool_specs, agent_gateway, agent_model,
                    max_tool_rounds, context, controller_label, transcript, sources,
                )
                if not controller_report.strip():
                    raise ApiError("Контролёр вернул пустой отчёт при перепроверке")
                agent_reports.append(
                    {"agent": controller_label + " (перепроверка)", "report": controller_report})
                (task_dir / f"revision_{round_number + 1}_controller.md").write_text(
                    controller_report, encoding="utf-8")
                self._emit("report", controller_report)
                final_report = controller_report

        summary = {
            "status": "accepted" if accepted else "rejected",
            "mode": mode, "rounds_used": len(verdicts),
            "task": self._request.task_text, "criteria": criteria_text,
            "task_dir": str(task_dir), "work_dir": str(work_dir),
            "agent_provider": agent_provider, "agent_model": agent_model,
            "orchestrator_provider": orchestrator_provider,
            "orchestrator_model": orchestrator_model,
            "agent_reports": agent_reports, "verdicts": verdicts,
            "sources": sources, "local_calls": len(transcript),
        }
        self._save_common(task_dir, summary, transcript, sources)
        if accepted:
            self._emit("finished",
                       ("accepted", f"Работа принята оркестратором. Результаты: {task_dir}"))
        else:
            self._emit("finished",
                       ("rejected",
                        f"Работа не принята за {total_rounds} раунд(ов). Материалы: {task_dir}"))

    def _save_common(self, task_dir, summary, transcript, sources):
        (task_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (task_dir / "transcript.json").write_text(
            json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
        (task_dir / "sources.json").write_text(
            json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")

    def _agent_turn(self, messages, tool_specs, gateway, agent_model, max_tool_rounds,
                    context, agent_label, transcript, sources):
        for tool_round in range(max_tool_rounds + 1):
            self._check_stop()

            try:
                completion = gateway.chat(
                    model=agent_model,
                    messages=messages,
                    tools=tool_specs or None,
                    max_tokens=_AGENT_MAX_TOKENS,
                )
            except ApiError:
                raise
            except Exception as exc:
                logger().exception("Ошибка вызова LLM у агента %s", agent_label)
                raise ApiError(f"Ошибка LLM: {exc}") from exc

            choice = completion.choices[0]
            message = choice.message
            tool_calls = list(getattr(message, "tool_calls", None) or [])

            assistant_dict = {"role": "assistant", "content": message.content}
            if tool_calls:
                assistant_dict["tool_calls"] = [
                    self._tool_call_to_dict(tc) for tc in tool_calls
                ]
            messages.append(assistant_dict)

            if not tool_calls:
                return message.content or ""

            if tool_round >= max_tool_rounds:
                raise ApiError(
                    f"{agent_label} превысил лимит циклов вызова локальных функций "
                    f"({max_tool_rounds})"
                )

            for tool_call in tool_calls:
                self._check_stop()
                function_name = str(
                    getattr(getattr(tool_call, "function", None), "name", "") or ""
                )
                raw_arguments = str(
                    getattr(getattr(tool_call, "function", None), "arguments", "{}") or "{}"
                )
                call_id = str(getattr(tool_call, "id", "") or "")

                try:
                    arguments = describe_arguments(raw_arguments)
                except ValueError as exc:
                    parsed_arguments = {"raw": raw_arguments[:500]}
                    call_result = {"ok": False, "error": str(exc)}
                else:
                    parsed_arguments = arguments
                    self._log_line(f"{agent_label} вызывает локальную функцию: {function_name}")
                    call_result = self._registry.execute_function(
                        function_name, arguments, context)

                transcript.append({
                    "agent": agent_label,
                    "function": function_name,
                    "arguments": parsed_arguments,
                    "result": call_result,
                })
                self._emit("plugin", {
                    "agent": agent_label,
                    "function": function_name,
                    "result": call_result,
                })
                self._collect_plugin_sources(function_name, call_result, sources)

                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(call_result, ensure_ascii=False),
                })

        raise ApiError("Внутренняя ошибка: цикл вызова локальных функций не завершился")

    @staticmethod
    def _tool_call_to_dict(tool_call):
        if hasattr(tool_call, "model_dump"):
            try:
                return tool_call.model_dump()
            except Exception:
                pass
        function_obj = getattr(tool_call, "function", None)
        return {
            "id": getattr(tool_call, "id", "") or "",
            "type": getattr(tool_call, "type", "function") or "function",
            "function": {
                "name": getattr(function_obj, "name", "") or "",
                "arguments": getattr(function_obj, "arguments", "{}") or "{}",
            },
        }

    def _collect_plugin_sources(self, function_name, result, sources):
        if not isinstance(result, dict) or not result.get("ok"):
            return
        added = False
        if function_name == "web_search":
            for entry in result.get("results", []) or []:
                if not isinstance(entry, dict):
                    continue
                url = str(entry.get("url", "") or "")
                if url and url not in self._source_urls:
                    self._source_urls.add(url)
                    sources.append({
                        "url": url,
                        "title": str(entry.get("title", "") or url),
                    })
                    added = True
        elif function_name in ("fetch_url", "browser_open", "browser_extract"):
            url = str(result.get("url", "") or "")
            if url and url not in self._source_urls:
                self._source_urls.add(url)
                sources.append({
                    "url": url,
                    "title": str(result.get("title", "") or url),
                })
                added = True
        if added:
            self._emit("sources", list(sources))

    def _verdict_payload(self, mode, final_report, agent_reports, transcript, sources):
        trimmed_transcript = []
        for entry in transcript[-40:]:
            trimmed_transcript.append({
                "agent": entry.get("agent", ""),
                "function": entry["function"],
                "arguments": json.dumps(
                    entry["arguments"], ensure_ascii=False
                )[:_TRANSCRIPT_ARGUMENTS_LIMIT],
                "result": json.dumps(
                    entry["result"], ensure_ascii=False
                )[:_TRANSCRIPT_RESULT_LIMIT],
            })
        trimmed_reports = [
            {"agent": r["agent"], "report": r["report"][:_REPORT_CHAR_LIMIT]}
            for r in agent_reports[-6:]
        ]
        return json.dumps({
            "task": self._request.task_text,
            "acceptance_criteria": self._request.criteria_text or "(не заданы)",
            "mode": mode,
            "agent_reports": trimmed_reports,
            "final_report": final_report[:_REPORT_CHAR_LIMIT],
            "execution_transcript": trimmed_transcript,
            "sources": sources[:20],
        }, ensure_ascii=False)
