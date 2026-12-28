"""Современный интерфейс AI Agent Studio на CustomTkinter (тёмная тема)."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import tkinter.filedialog as filedialog
import tkinter.messagebox as messagebox
from pathlib import Path

import customtkinter as ctk

from .api import ApiError, LLMGateway
from .core import (APP_TITLE, BROWSER_NAMES, LICENSE_DURATION_LABELS, LOG_DIR, MAX_KEY_AGE_DAYS,
                   PROVIDERS, USER_PLUGINS_DIR, AppError, LicenseError, LicenseManager, SettingsStore,
                   api_key_source, clear_api_key, format_duration, logger, resolve_api_key, save_api_key)
from .pipeline import TaskPipeline, TaskRequest
from .plugins import PluginRegistry

_MODE_LABELS = {"single": "1 агент (без оркестратора)",
                "duo": "2 агента + оркестратор",
                "trio": "3 агента + оркестратор"}
_MODE_VALUES = {label: key for key, label in _MODE_LABELS.items()}
_BROWSER_LABELS = {"edge": "Microsoft Edge", "opera": "Opera", "firefox": "Firefox", "yandex": "Яндекс Браузер"}
_PROVIDER_LABELS = {pid: cfg["title"] for pid, cfg in PROVIDERS.items()}
_PROVIDER_IDS_BY_LABEL = {label: pid for pid, label in _PROVIDER_LABELS.items()}


def open_folder(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        logger().error("Не удалось открыть папку %s: %s", path, exc)


def append_text(box: ctk.CTkTextbox, text: str) -> None:
    box.configure(state="normal")
    box.insert("end", text + "\n")
    box.see("end")
    box.configure(state="disabled")


def replace_text(box: ctk.CTkTextbox, text: str) -> None:
    box.configure(state="normal")
    box.delete("1.0", "end")
    box.insert("1.0", text)
    box.configure(state="disabled")


class PermissionDialog(ctk.CTkToplevel):
    def __init__(self, master, request):
        super().__init__(master)
        self._request = request
        self.title("Требуется разрешение")
        self.geometry("560x300")
        self.resizable(False, False)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", lambda: self._respond("deny"))
        ctk.CTkLabel(self, text="Агент запрашивает доступ ВНЕ рабочей папки",
                     font=ctk.CTkFont(size=16, weight="bold"), text_color="#e5c07b").pack(pady=(20, 8))
        ctk.CTkLabel(self, text=f"Операция: {getattr(request, 'operation', '?')}",
                     font=ctk.CTkFont(size=13)).pack(anchor="w", padx=24)
        ctk.CTkLabel(self, text=f"Путь: {getattr(request, 'path', '?')}", font=ctk.CTkFont(size=12),
                     wraplength=510, justify="left", text_color="gray").pack(anchor="w", padx=24, pady=(2, 14))
        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(pady=6)
        ctk.CTkButton(buttons, text="Разрешить", width=150, fg_color="#98c379", hover_color="#7fae62",
                      text_color="#101418", command=lambda: self._respond("allow")).grid(row=0, column=0, padx=6)
        ctk.CTkButton(buttons, text="Разрешить все вне папки\n(до конца задачи)", width=190,
                      command=lambda: self._respond("allow_all")).grid(row=0, column=1, padx=6)
        ctk.CTkButton(buttons, text="Запретить", width=120, fg_color="#e06c75", hover_color="#c95560",
                      command=lambda: self._respond("deny")).grid(row=0, column=2, padx=6)
        ctk.CTkLabel(self, text="Без ответа запрос будет автоматически отклонён через 10 минут.",
                     text_color="gray", font=ctk.CTkFont(size=11)).pack(pady=(10, 0))

    def _respond(self, choice):
        self._request.respond(choice)
        self.destroy()


class DeveloperDialog(ctk.CTkToplevel):
    def __init__(self, master, licenses: LicenseManager, on_change):
        super().__init__(master)
        self._licenses = licenses
        self._on_change = on_change
        self.title("Панель разработчика")
        self.geometry("640x700")
        self.resizable(False, False)
        self.grab_set()
        self._build_login()

    def _build_login(self):
        self._login_frame = ctk.CTkFrame(self)
        self._login_frame.pack(fill="both", expand=True, padx=24, pady=24)
        ctk.CTkLabel(self._login_frame, text="Вход разработчика",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(pady=(12, 16))
        self._login_entry = ctk.CTkEntry(self._login_frame, placeholder_text="Логин", width=280)
        self._login_entry.pack(pady=6)
        self._password_entry = ctk.CTkEntry(self._login_frame, placeholder_text="Пароль", show="*", width=280)
        self._password_entry.pack(pady=6)
        self._login_error = ctk.CTkLabel(self._login_frame, text="", text_color="#e06c75")
        self._login_error.pack(pady=4)
        ctk.CTkButton(self._login_frame, text="Войти", width=280, command=self._try_login).pack(pady=10)
        self._password_entry.bind("<Return>", lambda _e: self._try_login())

    def _try_login(self):
        if self._licenses.developer_login(self._login_entry.get(), self._password_entry.get()):
            self._login_frame.destroy()
            self._build_panel()
        else:
            self._login_error.configure(text="Неверный логин или пароль")

    def _build_panel(self):
        panel = ctk.CTkFrame(self)
        panel.pack(fill="both", expand=True, padx=16, pady=16)
        ctk.CTkLabel(panel, text="Выдача пересылаемых ключей",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(pady=(8, 10))
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(pady=6)
        ctk.CTkLabel(row, text="Срок действия:").grid(row=0, column=0, padx=6)
        self._duration_menu = ctk.CTkOptionMenu(row, values=LICENSE_DURATION_LABELS, width=150)
        self._duration_menu.set("7 дней")
        self._duration_menu.grid(row=0, column=1, padx=6)
        ctk.CTkButton(row, text="Сгенерировать ключ", command=self._generate).grid(row=0, column=2, padx=6)
        self._generated_key = ctk.CTkLabel(panel, text="", font=ctk.CTkFont(size=32, weight="bold"),
                                            text_color="#61afef")
        self._generated_key.pack(pady=(12, 2))
        ctk.CTkButton(panel, text="Копировать ключ", width=180, command=self._copy_key).pack(pady=4)
        ctk.CTkLabel(panel,
                     text=f"Передайте этот ключ пользователю — он активирует его на СВОЁМ ПК (интернет не нужен).\n"
                          f"Срок отсчитывается с момента активации. Ключ годен для активации {MAX_KEY_AGE_DAYS} дней с выдачи.\n"
                          f"Каждый ключ одноразовый на конкретном ПК; после истечения срока нужен новый ключ.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     justify="center", wraplength=580).pack(pady=(2, 8))
        ctk.CTkLabel(panel, text="Выданные на этом ПК ключи (справочно)",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=8)
        self._keys_scroll = ctk.CTkScrollableFrame(panel, height=240)
        self._keys_scroll.pack(fill="both", expand=True, padx=4, pady=6)
        self._refresh_keys()

    def _generate(self):
        try:
            duration_index = LICENSE_DURATION_LABELS.index(self._duration_menu.get())
            key = self._licenses.generate_key(duration_index)
        except LicenseError as exc:
            messagebox.showerror("Ошибка", str(exc), parent=self)
            return
        except Exception as exc:
            messagebox.showerror("Ошибка", f"Не удалось сгенерировать ключ: {exc}", parent=self)
            return
        self._generated_key.configure(text=key)
        self._refresh_keys()
        self._on_change()

    def _copy_key(self):
        key = self._generated_key.cget("text")
        if key:
            self.clipboard_clear()
            self.clipboard_append(key)

    def _refresh_keys(self):
        for child in self._keys_scroll.winfo_children():
            child.destroy()
        for record in reversed(self._licenses.keys_overview()):
            row = ctk.CTkFrame(self._keys_scroll)
            row.pack(fill="x", pady=3, padx=2)
            created = time.strftime("%d.%m.%Y %H:%M", time.localtime(record["created_at"]))
            term = (LICENSE_DURATION_LABELS[record["duration_index"]]
                    if 0 <= record["duration_index"] < len(LICENSE_DURATION_LABELS) else "?")
            info = f"{record['key']}  ·  выдан {created}  ·  срок {term}  ·  {record['state_label']}"
            ctk.CTkLabel(row, text=info, font=ctk.CTkFont(size=12)).pack(side="left", padx=8, pady=6)
            if record["state_label"] in ("активен (этот ПК)", "активирован", "выдан (не активирован)"):
                ctk.CTkButton(row, text="Отозвать", width=90, fg_color="#e06c75", hover_color="#c95560",
                              command=lambda k=record["key"]: self._revoke(k)).pack(side="right", padx=8)

    def _revoke(self, key: str):
        self._licenses.revoke_key(key)
        self._refresh_keys()
        self._on_change()


class ActivationDialog(ctk.CTkToplevel):
    def __init__(self, master, activate_callback):
        super().__init__(master)
        self._activate_callback = activate_callback
        self.title("Активация ключа")
        self.geometry("420x220")
        self.resizable(False, False)
        self.grab_set()
        ctk.CTkLabel(self, text="Введите регистрационный ключ",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(pady=(24, 12))
        self._key_entry = ctk.CTkEntry(self, placeholder_text="6 цифр", width=220, justify="center")
        self._key_entry.pack(pady=6)
        ctk.CTkButton(self, text="Активировать", width=220, command=self._submit).pack(pady=12)
        self._key_entry.bind("<Return>", lambda _e: self._submit())

    def _submit(self):
        if self._activate_callback(self._key_entry.get()):
            self.destroy()


class TaskView(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._current_round = 0
        self._current_agent = "Агент"
        self._task_dir = None
        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(self, text="Задача агентам", font=ctk.CTkFont(size=15, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2))
        self._task_box = ctk.CTkTextbox(self, height=88)
        self._task_box.grid(row=1, column=0, sticky="ew", padx=12)

        ctk.CTkLabel(self, text="Критерии приёмки (оркестратор проверяет по ним в режимах 2–3 агента)",
                     font=ctk.CTkFont(size=13, weight="bold")).grid(
            row=2, column=0, sticky="w", padx=12, pady=(8, 2))
        self._criteria_box = ctk.CTkTextbox(self, height=62)
        self._criteria_box.grid(row=3, column=0, sticky="ew", padx=12)

        options = ctk.CTkFrame(self, fg_color="transparent")
        options.grid(row=4, column=0, sticky="ew", padx=12, pady=(8, 2))
        ctk.CTkLabel(options, text="Режим:").grid(row=0, column=0, padx=(0, 4))
        self._mode_menu = ctk.CTkOptionMenu(options, values=list(_MODE_LABELS.values()), width=230)
        self._mode_menu.set(_MODE_LABELS[app.settings.values.get("run_mode", "duo")])
        self._mode_menu.grid(row=0, column=1, padx=(0, 14))
        ctk.CTkLabel(options, text="Раундов проверки:").grid(row=0, column=2, padx=(0, 4))
        self._rounds_menu = ctk.CTkOptionMenu(options, values=["1", "2", "3", "4", "5"], width=70)
        self._rounds_menu.set(str(app.settings.values["max_review_rounds"]))
        self._rounds_menu.grid(row=0, column=3, padx=(0, 18))
        self._provider_label = ctk.CTkLabel(options, text="", text_color="gray")
        self._provider_label.grid(row=0, column=4, sticky="w")
        self._refresh_provider_label()

        folder_row = ctk.CTkFrame(self, fg_color="transparent")
        folder_row.grid(row=5, column=0, sticky="ew", padx=12, pady=(2, 6))
        ctk.CTkLabel(folder_row, text="Рабочая папка агентов:").grid(row=0, column=0, padx=(0, 4))
        self._workdir_entry = ctk.CTkEntry(folder_row, width=430)
        self._workdir_entry.insert(0, app.settings.values.get("work_dir", ""))
        self._workdir_entry.grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(folder_row, text="Обзор…", width=80,
                      command=self._browse_workdir).grid(row=0, column=2, padx=(0, 14))
        ctk.CTkLabel(folder_row, text="Имя чертежа:").grid(row=0, column=3, padx=(0, 4))
        self._drawing_entry = ctk.CTkEntry(folder_row, width=140)
        self._drawing_entry.insert(0, "drawing.dwg")
        self._drawing_entry.grid(row=0, column=4)
        ctk.CTkLabel(self, text="Файлы внутри рабочей папки — свободно; вне её — программа спросит ваше разрешение. "
                                 "Приложения запускаются только из белого списка в разделе «Приложения».",
                     text_color="gray", font=ctk.CTkFont(size=11)).grid(row=6, column=0, sticky="w", padx=12)

        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.grid(row=7, column=0, sticky="ew", padx=12, pady=(4, 6))
        self._start_button = ctk.CTkButton(controls, text="▶  Выполнить задачу", width=180, command=self._start)
        self._start_button.grid(row=0, column=0, padx=(0, 8))
        self._stop_button = ctk.CTkButton(controls, text="■  Стоп", width=90, fg_color="#e06c75",
                                           hover_color="#c95560", state="disabled", command=self._stop)
        self._stop_button.grid(row=0, column=1, padx=(0, 12))
        self._progress = ctk.CTkProgressBar(controls, width=170, mode="indeterminate")
        self._progress.grid(row=0, column=2, padx=(0, 12))
        self._progress.set(0)
        self._status_label = ctk.CTkLabel(controls, text="Готово к работе", text_color="gray")
        self._status_label.grid(row=0, column=3, sticky="w")
        self._open_folder_button = ctk.CTkButton(
            controls, text="Папка задачи", width=110, state="disabled",
            command=lambda: open_folder(Path(self._task_dir)) if self._task_dir else None)
        self._open_folder_button.grid(row=0, column=4, padx=(12, 0))

        self._tabs = ctk.CTkTabview(self)
        self._tabs.grid(row=8, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.grid_rowconfigure(8, weight=1)
        for tab_name in ("Отчёты агентов", "Вердикты оркестратора", "Плагины, файлы и браузеры",
                          "Источники", "Ход выполнения"):
            self._tabs.add(tab_name)
            box = ctk.CTkTextbox(self._tabs.tab(tab_name), state="disabled",
                                 font=ctk.CTkFont(family="Consolas", size=12))
            box.pack(fill="both", expand=True)
        self._report_box = self._tabs.tab("Отчёты агентов").winfo_children()[0]
        self._verdict_box = self._tabs.tab("Вердикты оркестратора").winfo_children()[0]
        self._plugin_box = self._tabs.tab("Плагины, файлы и браузеры").winfo_children()[0]
        self._sources_box = self._tabs.tab("Источники").winfo_children()[0]
        self._live_box = self._tabs.tab("Ход выполнения").winfo_children()[0]

    def _refresh_provider_label(self):
        provider_id = self._app.settings.values.get("provider", "openai")
        provider_title = PROVIDERS.get(provider_id, {}).get("title", provider_id)
        agent_model = self._app.settings.values.get("agent_model") or "(по умолчанию провайдера)"
        self._provider_label.configure(text=f"LLM: {provider_title} · модель: {agent_model}")

    def _browse_workdir(self):
        chosen = filedialog.askdirectory(initialdir=self._workdir_entry.get() or str(Path.home()))
        if chosen:
            self._workdir_entry.delete(0, "end")
            self._workdir_entry.insert(0, chosen)

    def _start(self):
        task_text = self._task_box.get("1.0", "end").strip()
        if not task_text:
            messagebox.showwarning("Пустая задача", "Опишите задачу для агентов.")
            return
        work_dir = self._workdir_entry.get().strip()
        if not work_dir:
            messagebox.showwarning("Рабочая папка", "Укажите рабочую папку агентов.")
            return
        mode_key = _MODE_VALUES[self._mode_menu.get()]
        snapshot = dict(self._app.settings.values)
        snapshot["max_review_rounds"] = int(self._rounds_menu.get())
        snapshot["run_mode"] = mode_key
        snapshot["work_dir"] = work_dir
        self._app.settings.values["run_mode"] = mode_key
        self._app.settings.values["work_dir"] = work_dir
        self._app.settings.save()
        request = TaskRequest(
            task_text=task_text,
            criteria_text=self._criteria_box.get("1.0", "end").strip(),
            drawing_file_name=self._drawing_entry.get().strip() or "drawing.dwg",
            settings_snapshot=snapshot, mode=mode_key, work_dir=work_dir)
        self._app.start_task(request)

    def _stop(self):
        self._app.stop_task()

    def set_running(self, running: bool):
        self._start_button.configure(state="disabled" if running else "normal")
        self._stop_button.configure(state="normal" if running else "disabled")
        if running:
            self._progress.start()
        else:
            self._progress.stop()
            self._progress.set(0)
        self._refresh_provider_label()

    def handle_event(self, kind: str, payload):
        if kind == "log":
            append_text(self._live_box, payload)
        elif kind == "stage":
            self._status_label.configure(text=payload, text_color="#61afef")
        elif kind == "agent":
            self._current_agent = payload
            self._status_label.configure(text=payload, text_color="#61afef")
            append_text(self._live_box, f"--- {payload} ---")
        elif kind == "mode":
            append_text(self._live_box, f"Режим: {_MODE_LABELS.get(payload, payload)}")
        elif kind == "round":
            self._current_round = payload
        elif kind == "task_dir":
            self._task_dir = payload
            self._open_folder_button.configure(state="normal")
        elif kind == "report":
            append_text(self._report_box, f"\n========== {self._current_agent} ==========\n{payload}")
            self._tabs.set("Отчёты агентов")
        elif kind == "verdict":
            accepted = payload["accepted"]
            mark = "✅ ПРИНЯТО" if accepted else "❌ ОТКЛОНЕНО"
            lines = [f"\n--- Раунд {payload['round']}: {mark} ---", payload.get("summary", "")]
            for error in payload.get("errors", []):
                lines.append(f"  [{error['severity']}] {error['description']}")
                lines.append(f"      → исправление: {error['fix_instruction']}")
            append_text(self._verdict_box, "\n".join(lines))
            self._tabs.set("Вердикты оркестратора")
        elif kind == "plugin":
            result = payload["result"]
            mark = "OK" if result.get("ok") else "ОШИБКА"
            lines = [f"[{mark}] {payload.get('agent', '')} · {payload['function']}"]
            for key in ("file", "path", "destination", "url", "app_name", "pid", "exit_code", "backend"):
                if result.get(key) not in (None, ""):
                    lines.append(f"    {key}: {result[key]}")
            if result.get("entities_created") is not None:
                lines.append(f"    примитивов создано: {result['entities_created']}")
            if result.get("error"):
                lines.append(f"    ошибка: {result['error']}")
            for failure in result.get("failures", [])[:10]:
                lines.append(f"    сбой действия {failure.get('index')}: {failure.get('error')}")
            append_text(self._plugin_box, "\n".join(lines))
        elif kind == "sources":
            text = "\n".join(f"{i + 1}. {s['title']} — {s['url']}" for i, s in enumerate(payload))
            replace_text(self._sources_box, text)
        elif kind == "finished":
            status, message = payload
            self.set_running(False)
            color = {"accepted": "#98c379", "single_done": "#98c379", "rejected": "#e5c07b",
                     "stopped": "gray", "error": "#e06c75"}.get(status, "gray")
            self._status_label.configure(text=message, text_color=color)
            append_text(self._live_box, f"\n=== ЗАВЕРШЕНО ({status}): {message} ===")
            if status == "single_done":
                append_text(self._verdict_box, "Режим одного агента: оркестратор не запускался.")
            if status == "error":
                messagebox.showerror("Ошибка выполнения", message)


class PluginsView(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._scroll = ctk.CTkScrollableFrame(self)
        self._scroll.pack(fill="both", expand=True, padx=12, pady=12)
        self._local_vars = {}
        self._build()

    def _build(self):
        for child in self._scroll.winfo_children():
            child.destroy()
        ctk.CTkLabel(self._scroll, text="Локальные плагины (custom functions)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(4, 8))
        ctk.CTkLabel(self._scroll,
                     text="Агент вызывает эти функции через tool_calls; программа исполняет их локально. "
                          "Все операции с файлами внутри рабочей папки свободны, вне её — только с разрешения. "
                          "Приложения запускаются только из белого списка (раздел «Приложения»). "
                          "Веб-поиск использует ddgs (DuckDuckGo, Google, Yandex и др.) с поддержкой прокси.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(0, 12))
        enabled_local = self._app.settings.values["enabled_local_plugins"]
        for plugin_id, plugin in self._app.registry.local_plugins.items():
            var = ctk.BooleanVar(value=plugin_id in enabled_local)
            self._local_vars[plugin_id] = var
            ctk.CTkSwitch(self._scroll, text=plugin.title, variable=var, command=self._save,
                          font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w", pady=(6, 0))
            ctk.CTkLabel(self._scroll, text=plugin.description, text_color="gray",
                         font=ctk.CTkFont(size=11), wraplength=760,
                         justify="left").pack(anchor="w", padx=(28, 0))
        if self._app.registry.load_errors:
            ctk.CTkLabel(self._scroll,
                         text="Ошибки загрузки плагинов:\n" + "\n".join(self._app.registry.load_errors),
                         text_color="#e06c75", font=ctk.CTkFont(size=11),
                         wraplength=760, justify="left").pack(anchor="w", pady=(12, 0))
        buttons = ctk.CTkFrame(self._scroll, fg_color="transparent")
        buttons.pack(anchor="w", pady=16)
        ctk.CTkButton(buttons, text="Обновить плагины", command=self._reload).pack(side="left", padx=(0, 8))
        ctk.CTkButton(buttons, text="Открыть папку плагинов",
                      command=lambda: open_folder(USER_PLUGINS_DIR)).pack(side="left")
        ctk.CTkLabel(self._scroll,
                     text="Свой плагин: положите .py файл с наследником LocalPlugin в папку plugins_user и нажмите «Обновить».",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(8, 0))

    def _save(self):
        self._app.settings.values["enabled_local_plugins"] = [k for k, v in self._local_vars.items() if v.get()]
        self._app.settings.save()

    def _reload(self):
        self._app.registry.reload()
        self._local_vars = {}
        self._build()


class AllowedAppsView(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self._app = app
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(12, 4))
        ctk.CTkLabel(top, text="Разрешённые приложения (белый список)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(top,
                     text="Агент сможет запускать ТОЛЬКО указанные здесь приложения и получать результаты их работы. "
                          "Плагин applications исполнит запрос на запуск и (опционально) дождётся завершения процесса.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(2, 8))
        ctk.CTkButton(top, text="Добавить приложение…", width=200, command=self._add).pack(anchor="w")
        self._list = ctk.CTkScrollableFrame(self)
        self._list.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self._refresh()

    def _add(self):
        path = filedialog.askopenfilename(title="Выберите исполняемый файл",
                                           filetypes=[("Исполняемые файлы", "*.exe"), ("Все файлы", "*.*")])
        if not path:
            return
        resolved = str(Path(path).resolve())
        default_name = Path(resolved).stem
        dialog = ctk.CTkInputDialog(text=f"Имя для запуска (будет использоваться агентом):\n{resolved}",
                                     title="Имя приложения")
        name = (dialog.get_input() or default_name).strip()
        if not name:
            name = default_name
        self._app.settings.values["allowed_applications"][name] = resolved
        self._app.settings.save()
        logger().info("В белый список добавлено приложение %s -> %s", name, resolved)
        self._refresh()

    def _remove(self, name: str):
        if messagebox.askyesno("Удалить", f"Удалить '{name}' из белого списка?"):
            self._app.settings.values["allowed_applications"].pop(name, None)
            self._app.settings.save()
            logger().info("Из белого списка удалено приложение %s", name)
            self._refresh()

    def _refresh(self):
        for child in self._list.winfo_children():
            child.destroy()
        apps = self._app.settings.values.get("allowed_applications") or {}
        if not apps:
            ctk.CTkLabel(self._list, text="Список пуст. Агент не сможет запускать никакие приложения.",
                         text_color="gray").pack(anchor="w", padx=8, pady=8)
            return
        for name, path in sorted(apps.items()):
            row = ctk.CTkFrame(self._list)
            row.pack(fill="x", pady=3, padx=2)
            ctk.CTkLabel(row, text=name, width=180, anchor="w",
                         font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=8)
            ctk.CTkLabel(row, text=path, text_color="gray",
                         font=ctk.CTkFont(size=11), anchor="w").pack(side="left", padx=8, fill="x", expand=True)
            ctk.CTkButton(row, text="Удалить", width=90, fg_color="#e06c75", hover_color="#c95560",
                          command=lambda n=name: self._remove(n)).pack(side="right", padx=8)


class SettingsView(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._scroll = ctk.CTkScrollableFrame(self)
        self._scroll.pack(fill="both", expand=True, padx=12, pady=12)
        self._driver_entries = {}
        self._build()

    def _build(self):
        self._build_provider_section()
        self._build_agent_model_section()
        self._build_orchestrator_section()
        self._build_behavior_section()
        self._build_search_section()
        self._build_folders_section()
        self._build_browser_section()
        ctk.CTkButton(self._scroll, text="Сохранить настройки", width=200,
                      command=self._save_settings).pack(anchor="w", pady=16)

    def _build_provider_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="LLM-провайдер (рабочий агент)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(4, 6))
        prov_row = ctk.CTkFrame(scroll, fg_color="transparent")
        prov_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(prov_row, text="Провайдер:").grid(row=0, column=0, padx=(0, 6))
        current_provider = self._app.settings.values.get("provider", "openai")
        if current_provider not in _PROVIDER_LABELS:
            current_provider = "openai"
        self._provider_combo = ctk.CTkOptionMenu(
            prov_row, values=list(_PROVIDER_LABELS.values()), width=260,
            command=self._on_provider_change)
        self._provider_combo.set(_PROVIDER_LABELS[current_provider])
        self._provider_combo.grid(row=0, column=1)

        key_row = ctk.CTkFrame(scroll, fg_color="transparent")
        key_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(key_row, text="API-ключ:").grid(row=0, column=0, padx=(0, 6))
        self._key_entry = ctk.CTkEntry(key_row, show="*", width=380, placeholder_text="ключ выбранного провайдера")
        self._key_entry.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(key_row, text="Сохранить", width=100, command=self._save_key).grid(row=0, column=2, padx=(0, 6))
        ctk.CTkButton(key_row, text="Проверить", width=100, command=self._test_connection).grid(row=0, column=3, padx=(0, 6))
        ctk.CTkButton(key_row, text="Удалить", width=90, fg_color="#e06c75", hover_color="#c95560",
                      command=self._clear_key).grid(row=0, column=4)

        self._key_status = ctk.CTkLabel(scroll, text="", text_color="gray", font=ctk.CTkFont(size=11))
        self._key_status.pack(anchor="w", pady=(2, 4))

        self._custom_base_row = ctk.CTkFrame(scroll, fg_color="transparent")
        ctk.CTkLabel(self._custom_base_row, text="Base URL (только для custom):").pack(side="left", padx=(0, 6))
        self._custom_base_entry = ctk.CTkEntry(self._custom_base_row, width=480,
                                                placeholder_text="https://api.example.com/v1")
        self._custom_base_entry.insert(0, self._app.settings.values.get("custom_base_url", ""))
        self._custom_base_entry.pack(side="left")

        ctk.CTkLabel(scroll,
                     text="Ключ берётся из переменной окружения провайдера (приоритет) или из защищённого хранилища. "
                          "Для локальных провайдеров (Ollama/LM Studio) ключ не требуется.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(2, 12))
        self._refresh_provider_state()

    def _build_agent_model_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Модель рабочего агента",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(8, 6))
        row = ctk.CTkFrame(scroll, fg_color="transparent")
        row.pack(anchor="w", pady=4)
        ctk.CTkLabel(row, text="Модель:").grid(row=0, column=0, padx=(0, 6))
        current = self._app.settings.values.get("agent_model") or ""
        self._agent_model_combo = ctk.CTkComboBox(row, values=[current or "(модель по умолчанию)"], width=380)
        self._agent_model_combo.set(current or "(модель по умолчанию)")
        self._agent_model_combo.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(row, text="Загрузить модели", width=150,
                      command=self._load_agent_models).grid(row=0, column=2)
        self._agent_model_status = ctk.CTkLabel(scroll, text="", text_color="gray",
                                                 font=ctk.CTkFont(size=11))
        self._agent_model_status.pack(anchor="w", pady=(2, 12))

    def _build_orchestrator_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Оркестратор (проверка в режимах 2–3 агента)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(8, 6))
        prov_row = ctk.CTkFrame(scroll, fg_color="transparent")
        prov_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(prov_row, text="Провайдер:").grid(row=0, column=0, padx=(0, 6))
        current_orch = self._app.settings.values.get("orchestrator_provider") or \
                       self._app.settings.values.get("provider", "openai")
        if current_orch not in _PROVIDER_LABELS:
            current_orch = "openai"
        self._orch_provider_combo = ctk.CTkOptionMenu(
            prov_row, values=list(_PROVIDER_LABELS.values()), width=260)
        self._orch_provider_combo.set(_PROVIDER_LABELS[current_orch])
        self._orch_provider_combo.grid(row=0, column=1)
        model_row = ctk.CTkFrame(scroll, fg_color="transparent")
        model_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(model_row, text="Модель:").grid(row=0, column=0, padx=(0, 6))
        current_model = self._app.settings.values.get("orchestrator_model") or ""
        self._orch_model_combo = ctk.CTkComboBox(model_row,
                                                  values=[current_model or "(модель по умолчанию)"], width=380)
        self._orch_model_combo.set(current_model or "(модель по умолчанию)")
        self._orch_model_combo.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(model_row, text="Загрузить модели", width=150,
                      command=self._load_orch_models).grid(row=0, column=2)
        self._orch_status = ctk.CTkLabel(scroll,
                                          text="Оркестратор должен поддерживать JSON-режим (response_format=json_object или json_schema). "
                                               "При отсутствии поддержки выполняется обычный chat с парсингом JSON.",
                                          text_color="gray", font=ctk.CTkFont(size=11),
                                          wraplength=760, justify="left")
        self._orch_status.pack(anchor="w", pady=(2, 12))

    def _build_behavior_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Поведение агента",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(8, 6))
        row = ctk.CTkFrame(scroll, fg_color="transparent")
        row.pack(anchor="w", pady=4)
        ctk.CTkLabel(row, text="Макс. шагов агента (max_steps):").grid(row=0, column=0, padx=(0, 6))
        self._steps_menu = ctk.CTkOptionMenu(row, values=["4", "8", "12", "16", "24", "32"], width=80)
        self._steps_menu.set(str(self._app.settings.values["agent_max_steps"]))
        self._steps_menu.grid(row=0, column=1, padx=(0, 18))
        ctk.CTkLabel(row, text="Раундов проверки:").grid(row=0, column=2, padx=(0, 6))
        self._rounds_menu = ctk.CTkOptionMenu(row, values=["1", "2", "3", "4", "5"], width=70)
        self._rounds_menu.set(str(self._app.settings.values["max_review_rounds"]))
        self._rounds_menu.grid(row=0, column=3)

    def _build_search_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Поиск (ddgs)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(16, 6))
        ctk.CTkLabel(scroll,
                     text="Backend: auto (DuckDuckGo + fallback), duckduckgo, google, yandex, bing, brave "
                          "или комбинация через запятую. Прокси: http://, https:// или socks5h://.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(0, 6))

        backend_row = ctk.CTkFrame(scroll, fg_color="transparent")
        backend_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(backend_row, text="Backend:").grid(row=0, column=0, padx=(0, 6))
        backend_values = ["auto", "duckduckgo", "google", "yandex", "bing", "brave",
                          "duckduckgo,google", "duckduckgo,yandex", "google,yandex",
                          "duckduckgo,google,yandex"]
        self._search_backend_menu = ctk.CTkOptionMenu(backend_row, values=backend_values, width=220)
        current_backend = self._app.settings.values.get("search_backend") or "auto"
        if current_backend not in backend_values:
            self._search_backend_menu.configure(values=[current_backend, *backend_values])
        self._search_backend_menu.set(current_backend)
        self._search_backend_menu.grid(row=0, column=1)

        proxy_row = ctk.CTkFrame(scroll, fg_color="transparent")
        proxy_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(proxy_row, text="Прокси:").grid(row=0, column=0, padx=(0, 6))
        self._search_proxy_entry = ctk.CTkEntry(proxy_row, width=480,
                                                 placeholder_text="socks5h://127.0.0.1:9150 или http://user:pass@host:port")
        self._search_proxy_entry.insert(0, self._app.settings.values.get("search_proxy", ""))
        self._search_proxy_entry.grid(row=0, column=1)

    def _build_folders_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Папки и таймаут",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(16, 6))
        ws_row = ctk.CTkFrame(scroll, fg_color="transparent")
        ws_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(ws_row, text="Папка артефактов (workspace):").grid(row=0, column=0, padx=(0, 6))
        self._workspace_entry = ctk.CTkEntry(ws_row, width=430)
        self._workspace_entry.insert(0, self._app.settings.values["workspace_dir"])
        self._workspace_entry.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(ws_row, text="Обзор…", width=80,
                      command=lambda: self._browse(self._workspace_entry)).grid(row=0, column=2)
        work_row = ctk.CTkFrame(scroll, fg_color="transparent")
        work_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(work_row, text="Рабочая папка по умолчанию:").grid(row=0, column=0, padx=(0, 6))
        self._workdir_entry = ctk.CTkEntry(work_row, width=430)
        self._workdir_entry.insert(0, self._app.settings.values.get("work_dir", ""))
        self._workdir_entry.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(work_row, text="Обзор…", width=80,
                      command=lambda: self._browse(self._workdir_entry)).grid(row=0, column=2)
        timeout_row = ctk.CTkFrame(scroll, fg_color="transparent")
        timeout_row.pack(anchor="w", pady=4)
        ctk.CTkLabel(timeout_row, text="Таймаут запроса, сек:").grid(row=0, column=0, padx=(0, 6))
        self._timeout_menu = ctk.CTkOptionMenu(timeout_row,
                                                values=["300", "600", "900", "1500", "1800"], width=100)
        self._timeout_menu.set(str(self._app.settings.values["request_timeout_seconds"]))
        self._timeout_menu.grid(row=0, column=1)

    def _build_browser_section(self):
        scroll = self._scroll
        ctk.CTkLabel(scroll, text="Браузеры: пути к драйверам (необязательно)",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", pady=(16, 6))
        ctk.CTkLabel(scroll,
                     text="Edge и Firefox: Selenium Manager сам скачает драйвер (нужен интернет при первом запуске). "
                          "Opera и Яндекс: нужен chromedriver соответствующей версии Chromium — укажите путь ниже. "
                          "Сами браузеры должны быть установлены на ПК.",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=760, justify="left").pack(anchor="w", pady=(0, 6))
        for browser in BROWSER_NAMES:
            row = ctk.CTkFrame(scroll, fg_color="transparent")
            row.pack(anchor="w", pady=3)
            ctk.CTkLabel(row, text=f"{_BROWSER_LABELS[browser]}:", width=150).grid(
                row=0, column=0, padx=(0, 6), sticky="w")
            entry = ctk.CTkEntry(row, width=430,
                                  placeholder_text="путь к драйверу (оставьте пустым для авто)")
            entry.insert(0, self._app.settings.values["browser_driver_paths"].get(browser, ""))
            entry.grid(row=0, column=1, padx=(0, 8))
            ctk.CTkButton(row, text="Файл…", width=70,
                          command=lambda e=entry: self._pick_driver(e)).grid(row=0, column=2)
            self._driver_entries[browser] = entry

    def _current_provider_id(self):
        return _PROVIDER_IDS_BY_LABEL[self._provider_combo.get()]

    def _current_orch_provider_id(self):
        return _PROVIDER_IDS_BY_LABEL[self._orch_provider_combo.get()]

    def _on_provider_change(self, _choice=None):
        self._refresh_provider_state()
        self._refresh_provider_key_status()

    def _refresh_provider_state(self):
        provider_id = self._current_provider_id()
        if provider_id == "custom":
            if not self._custom_base_row.winfo_ismapped():
                self._custom_base_row.pack(anchor="w", pady=4)
        else:
            self._custom_base_row.pack_forget()
        cfg = PROVIDERS.get(provider_id, {})
        needs_key = cfg.get("needs_key", True)
        state = "normal" if needs_key else "disabled"
        self._key_entry.configure(state=state,
                                   placeholder_text="ключ выбранного провайдера" if needs_key
                                   else "не требуется (локальный провайдер)")
        self._refresh_provider_key_status()

    def _refresh_provider_key_status(self):
        provider_id = self._current_provider_id()
        source = api_key_source(provider_id)
        env_var = PROVIDERS.get(provider_id, {}).get("env") or "—"
        label = {"env": f"источник: переменная окружения {env_var}",
                 "vault": "источник: защищённое хранилище программы",
                 "none": "ключ не задан"}[source]
        cfg = PROVIDERS.get(provider_id, {})
        needs_key = cfg.get("needs_key", True)
        if not needs_key and source == "none":
            label = "ключ не требуется"
        self._key_status.configure(text=f"Провайдер: {cfg.get('title', provider_id)} · " + label)

    def _save_key(self):
        provider_id = self._current_provider_id()
        key = self._key_entry.get().strip()
        if not key:
            messagebox.showwarning("Пустой ключ", "Введите API-ключ.")
            return
        try:
            save_api_key(provider_id, key)
        except AppError as exc:
            messagebox.showerror("Ошибка", str(exc))
            return
        self._key_entry.delete(0, "end")
        self._refresh_provider_key_status()
        messagebox.showinfo("Сохранено", f"API-ключ провайдера {PROVIDERS[provider_id]['title']} сохранён.")

    def _clear_key(self):
        provider_id = self._current_provider_id()
        if messagebox.askyesno("Удалить ключ",
                                 f"Удалить сохранённый ключ провайдера {PROVIDERS[provider_id]['title']}?"):
            clear_api_key(provider_id)
            self._refresh_provider_key_status()

    def _test_connection(self):
        provider_id = self._current_provider_id()
        api_key = resolve_api_key(provider_id)
        needs_key = PROVIDERS[provider_id].get("needs_key", True)
        if needs_key and not api_key:
            messagebox.showwarning("Нет ключа", "Сначала сохраните API-ключ выбранного провайдера.")
            return
        custom_base = self._custom_base_entry.get().strip()
        model = (self._agent_model_combo.get() or "").strip()
        if model == "(модель по умолчанию)" or not model:
            model = PROVIDERS[provider_id].get("default_model", "")
        if not model:
            messagebox.showwarning("Модель", "Укажите модель для проверки.")
            return
        self._key_status.configure(text="Проверка подключения…", text_color="#61afef")

        def worker():
            try:
                gateway = LLMGateway(provider_id, api_key, 120, custom_base)
                completion = gateway.chat(
                    model=model,
                    messages=[{"role": "user", "content": "Ответь одним словом: OK"}],
                    max_tokens=16)
                text = (completion.choices[0].message.content or "").strip()[:80]
                self.after(0, lambda: self._key_status.configure(
                    text=f"Успех: модель {model} ответила «{text}»", text_color="#98c379"))
            except ApiError as exc:
                self.after(0, lambda e=str(exc): self._key_status.configure(text=e, text_color="#e06c75"))
            except Exception as exc:
                self.after(0, lambda e=str(exc): self._key_status.configure(text=f"Ошибка: {e}", text_color="#e06c75"))
        threading.Thread(target=worker, name="SmokeTest", daemon=True).start()

    def _load_agent_models(self):
        self._load_models_for(self._current_provider_id(), self._agent_model_combo,
                                self._agent_model_status)

    def _load_orch_models(self):
        self._load_models_for(self._current_orch_provider_id(), self._orch_model_combo,
                                self._orch_status)

    def _load_models_for(self, provider_id, combo, status_label):
        api_key = resolve_api_key(provider_id)
        needs_key = PROVIDERS[provider_id].get("needs_key", True)
        if needs_key and not api_key:
            messagebox.showwarning("Нет ключа", "Сначала сохраните API-ключ этого провайдера.")
            return
        custom_base = self._custom_base_entry.get().strip()
        status_label.configure(text="Загрузка каталога моделей…", text_color="#61afef")

        def worker():
            try:
                gateway = LLMGateway(provider_id, api_key, 120, custom_base)
                model_ids = gateway.list_models()
                def update():
                    combo.configure(values=model_ids or [combo.get()])
                    if model_ids:
                        combo.set(model_ids[0])
                    status_label.configure(text=f"Загружено моделей: {len(model_ids)}",
                                             text_color="#98c379")
                self.after(0, update)
            except ApiError as exc:
                self.after(0, lambda e=str(exc): status_label.configure(text=e, text_color="#e06c75"))
            except Exception as exc:
                self.after(0, lambda e=str(exc): status_label.configure(text=f"Ошибка: {e}", text_color="#e06c75"))
        threading.Thread(target=worker, name="LoadModels", daemon=True).start()

    def _browse(self, entry):
        chosen = filedialog.askdirectory(initialdir=entry.get() or str(Path.home()))
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, chosen)

    def _pick_driver(self, entry):
        chosen = filedialog.askopenfilename(title="Выберите файл драйвера",
                                              filetypes=[("Исполняемые файлы", "*.exe"), ("Все файлы", "*.*")])
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, chosen)

    def _save_settings(self):
        values = self._app.settings.values
        provider_id = self._current_provider_id()
        orch_provider_id = self._current_orch_provider_id()
        values["provider"] = provider_id
        values["custom_base_url"] = self._custom_base_entry.get().strip() if provider_id == "custom" else ""
        values["agent_model"] = "" if self._agent_model_combo.get() == "(модель по умолчанию)" \
            else self._agent_model_combo.get().strip()
        values["orchestrator_provider"] = orch_provider_id
        values["orchestrator_model"] = "" if self._orch_model_combo.get() == "(модель по умолчанию)" \
            else self._orch_model_combo.get().strip()
        values["agent_max_steps"] = int(self._steps_menu.get())
        values["max_review_rounds"] = int(self._rounds_menu.get())
        values["search_backend"] = self._search_backend_menu.get()
        values["search_proxy"] = self._search_proxy_entry.get().strip()
        values["workspace_dir"] = self._workspace_entry.get().strip() or values["workspace_dir"]
        values["work_dir"] = self._workdir_entry.get().strip() or values["work_dir"]
        values["request_timeout_seconds"] = int(self._timeout_menu.get())
        values["browser_driver_paths"] = {b: e.get().strip() for b, e in self._driver_entries.items()}
        self._app.settings.save()
        try:
            self._app.views["task"]._refresh_provider_label()
        except Exception:
            pass
        messagebox.showinfo("Сохранено", "Настройки сохранены.")


class LogView(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self._app = app
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(12, 4))
        ctk.CTkButton(top, text="Обновить", width=110, command=self.refresh).pack(side="left", padx=(0, 8))
        ctk.CTkButton(top, text="Открыть папку журнала", width=170,
                      command=lambda: open_folder(LOG_DIR)).pack(side="left")
        self._box = ctk.CTkTextbox(self, state="disabled", font=ctk.CTkFont(family="Consolas", size=12))
        self._box.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self.refresh()

    def refresh(self):
        log_file = LOG_DIR / "studio.log"
        try:
            if log_file.exists():
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                replace_text(self._box, "\n".join(lines[-500:]))
            else:
                replace_text(self._box, "Журнал пока пуст.")
        except Exception as exc:
            replace_text(self._box, f"Не удалось прочитать журнал: {exc}")


class App(ctk.CTk):
    def __init__(self, settings: SettingsStore, licenses: LicenseManager, registry: PluginRegistry):
        super().__init__()
        self.settings = settings
        self.licenses = licenses
        self.registry = registry
        self.events: queue.Queue = queue.Queue()
        self.pipeline: TaskPipeline | None = None
        self._blocked = False
        self.title(APP_TITLE)
        self.geometry("1360x880")
        self.minsize(1140, 720)
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.report_callback_exception = self._tk_exception
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_content()
        self._build_block_screen()
        state = self.licenses.status()
        if state.ok:
            self._show_main()
        else:
            self._block(state.message)
        self._refresh_license_badge()
        self.after(100, self._poll_events)
        self.after(30000, self._license_tick)
        self.after(3000, self._log_tick)
        logger().info("Интерфейс запущен")

    def _build_sidebar(self):
        self._sidebar = ctk.CTkFrame(self, width=230, corner_radius=0)
        self._sidebar.grid(row=0, column=0, sticky="nsew")
        self._sidebar.grid_rowconfigure(9, weight=1)
        ctk.CTkLabel(self._sidebar, text="AI \nAgent Studio",
                     font=ctk.CTkFont(size=22, weight="bold"),
                     justify="left").grid(row=0, column=0, padx=20, pady=(24, 20), sticky="w")
        self._nav_buttons = {}
        nav_items = [("task", "🎯  Задача"), ("plugins", "🧩  Плагины"),
                     ("apps", "🔒  Приложения"), ("settings", "⚙  Настройки"), ("log", "📜  Журнал")]
        for index, (name, label) in enumerate(nav_items, start=1):
            button = ctk.CTkButton(self._sidebar, text=label, anchor="w", height=40,
                                    fg_color="transparent", hover_color="#2d333b",
                                    command=lambda n=name: self.show_view(n))
            button.grid(row=index, column=0, padx=12, pady=3, sticky="ew")
            self._nav_buttons[name] = button
        self._license_badge = ctk.CTkLabel(self._sidebar, text="", font=ctk.CTkFont(size=12),
                                             wraplength=200, justify="left")
        self._license_badge.grid(row=10, column=0, padx=20, pady=(8, 4), sticky="w")
        ctk.CTkButton(self._sidebar, text="Активировать ключ",
                      command=self._open_activation).grid(row=11, column=0, padx=12, pady=3, sticky="ew")
        ctk.CTkButton(self._sidebar, text="Вход разработчика",
                      command=self._open_developer).grid(row=12, column=0, padx=12, pady=(3, 16), sticky="ew")

    def _build_content(self):
        self._content = ctk.CTkFrame(self, fg_color="transparent")
        self._content.grid(row=0, column=1, sticky="nsew")
        self._content.grid_columnconfigure(0, weight=1)
        self._content.grid_rowconfigure(0, weight=1)
        self.views = {
            "task": TaskView(self._content, self),
            "plugins": PluginsView(self._content, self),
            "apps": AllowedAppsView(self._content, self),
            "settings": SettingsView(self._content, self),
            "log": LogView(self._content, self),
        }
        for view in self.views.values():
            view.grid(row=0, column=0, sticky="nsew")
        self._current_view = "task"
        self.show_view("task")

    def _build_block_screen(self):
        self._block_frame = ctk.CTkFrame(self)
        self._block_frame.grid_columnconfigure(0, weight=1)
        self._block_message = ctk.CTkLabel(self._block_frame, text="",
                                             font=ctk.CTkFont(size=18, weight="bold"),
                                             text_color="#e06c75", wraplength=640, justify="center")
        self._block_message.grid(row=0, column=0, padx=40, pady=(120, 20))
        ctk.CTkLabel(self._block_frame, text="Введите регистрационный ключ (6 цифр):",
                     font=ctk.CTkFont(size=14)).grid(row=1, column=0, pady=(0, 8))
        self._block_key_entry = ctk.CTkEntry(self._block_frame, width=240,
                                               justify="center", placeholder_text="000000")
        self._block_key_entry.grid(row=2, column=0, pady=6)
        self._block_key_entry.bind("<Return>", lambda _e: self._activate_from_block())
        ctk.CTkButton(self._block_frame, text="Активировать", width=240,
                      command=self._activate_from_block).grid(row=3, column=0, pady=10)
        ctk.CTkButton(self._block_frame, text="Вход разработчика", width=240, fg_color="#3a3f47",
                      command=self._open_developer).grid(row=4, column=0, pady=4)
        ctk.CTkButton(self._block_frame, text="Выход", width=240, fg_color="#e06c75",
                      hover_color="#c95560", command=self._on_close).grid(row=5, column=0, pady=4)

    def show_view(self, name: str):
        self._current_view = name
        self.views[name].tkraise()
        for nav_name, button in self._nav_buttons.items():
            button.configure(fg_color="#1f6aa5" if nav_name == name else "transparent")
        if name == "log":
            self.views["log"].refresh()

    def _show_main(self):
        self._blocked = False
        self._block_frame.grid_forget()
        self._sidebar.grid(row=0, column=0, sticky="nsew")
        self._content.grid(row=0, column=1, sticky="nsew")

    def _block(self, reason: str):
        self._blocked = True
        self.stop_task()
        self._sidebar.grid_forget()
        self._content.grid_forget()
        self._block_message.configure(text=reason)
        self._block_frame.grid(row=0, column=0, columnspan=2, sticky="nsew")
        logger().warning("Программа заблокирована: %s", reason)

    def _refresh_license_badge(self):
        state = self.licenses.status()
        if state.ok:
            self._license_badge.configure(
                text=f"🟢 Лицензия активна\nосталось {format_duration(state.seconds_left)}",
                text_color="#98c379")
        else:
            self._license_badge.configure(text="🔴 Нет действующей лицензии", text_color="#e06c75")

    def _license_tick(self):
        state = self.licenses.status()
        self._refresh_license_badge()
        if not state.ok and not self._blocked:
            self._block(state.message)
        self.after(30000, self._license_tick)

    def _log_tick(self):
        if not self._blocked and self._current_view == "log":
            self.views["log"].refresh()
        self.after(3000, self._log_tick)

    def _activate_key(self, key: str) -> bool:
        try:
            state = self.licenses.activate(key)
        except LicenseError as exc:
            messagebox.showerror("Ошибка активации", str(exc))
            return False
        self._refresh_license_badge()
        if state.ok:
            self._show_main()
            messagebox.showinfo("Активация", f"Ключ активирован. Срок: {format_duration(state.seconds_left)}")
            return True
        messagebox.showerror("Ошибка активации", state.message)
        return False

    def _activate_from_block(self):
        self._activate_key(self._block_key_entry.get())

    def _open_activation(self):
        ActivationDialog(self, self._activate_key)

    def _open_developer(self):
        DeveloperDialog(self, self.licenses, self._on_license_change)

    def _on_license_change(self):
        self._refresh_license_badge()
        state = self.licenses.status()
        if state.ok and self._blocked:
            self._show_main()
        elif not state.ok and not self._blocked:
            self._block(state.message)

    def start_task(self, request: TaskRequest):
        if self._blocked:
            messagebox.showerror("Лицензия", "Программа заблокирована. Активируйте ключ.")
            return
        provider_id = request.settings_snapshot.get("provider", self.settings.values.get("provider", "openai"))
        needs_key = PROVIDERS.get(provider_id, {}).get("needs_key", True)
        if needs_key and not resolve_api_key(provider_id):
            provider_title = PROVIDERS.get(provider_id, {}).get("title", provider_id)
            messagebox.showwarning("Нет API-ключа",
                                     f"Не задан ключ провайдера {provider_title}. Откройте «Настройки».")
            self.show_view("settings")
            return
        if self.pipeline and self.pipeline.is_alive():
            messagebox.showwarning("Занято",
                                     "Задача уже выполняется. Дождитесь завершения или нажмите «Стоп».")
            return
        self.views["task"].set_running(True)
        self.pipeline = TaskPipeline(request, self.registry, self.events)
        self.pipeline.start()
        logger().info("Задача запущена пользователем (режим %s, провайдер %s)",
                      request.mode, provider_id)

    def stop_task(self):
        if self.pipeline and self.pipeline.is_alive():
            self.pipeline.request_stop()

    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "permission":
                    PermissionDialog(self, payload)
                else:
                    self.views["task"].handle_event(kind, payload)
                if kind == "finished":
                    self.pipeline = None
        except queue.Empty:
            pass
        except Exception as exc:
            logger().exception("Ошибка обработки события интерфейса: %s", exc)
        self.after(100, self._poll_events)

    def _tk_exception(self, exc_type, exc_value, exc_traceback):
        logger().critical("Ошибка интерфейса Tk", exc_info=(exc_type, exc_value, exc_traceback))
        try:
            messagebox.showerror("Ошибка интерфейса", f"{exc_type.__name__}: {exc_value}")
        except Exception:
            pass

    def _on_close(self):
        self.stop_task()
        self.registry.cleanup()
        logger().info("Завершение программы")
        self.destroy()
