"""Плагины: файлы (с контролем доступа), браузеры, AutoCAD, локальные web_search/fetch_url,
запуск разрешённых приложений и пользовательские плагины.

Веб-поиск реализован через библиотеку ddgs (DuckDuckGo, Google, Yandex, Bing и др.)
с поддержкой прокси. Операции с файлами вне рабочих папок проходят через PermissionBroker.
Запуск приложений — только из белого списка settings["allowed_applications"].
"""
from __future__ import annotations

import glob
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import USER_PLUGINS_DIR, logger

SERVER_TOOL_CATALOG: List[Dict[str, Any]] = []

_MAX_DRAW_ACTIONS = 2000
_MAX_COORDINATE = 1e9
_MAX_TEXT_FILE_CHARS = 2_000_000
_MAX_READ_BYTES = 5_000_000
_READ_CHAR_LIMIT = 60_000
_LIST_ENTRY_LIMIT = 500
_MAX_FETCH_BYTES = 8_000_000
_MAX_FETCH_TEXT = 100_000
_MAX_SEARCH_RESULTS = 30
_MAX_APP_OUTPUT = 32_000
_HTTP_TIMEOUT = 30.0
_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_BROWSER_TITLES = {"edge": "Microsoft Edge", "opera": "Opera", "firefox": "Firefox", "yandex": "Яндекс Браузер"}

_EXTRACT_SCRIPT = """
const text = document.body ? (document.body.innerText || "") : "";
const links = Array.from(document.links || []).map(a => ({
  text: (a.innerText || a.textContent || "").trim().slice(0, 160), href: a.href || ""
})).filter(l => l.href);
const tables = Array.from(document.querySelectorAll("table")).slice(0, 12).map(t =>
  Array.from(t.rows || []).slice(0, 80).map(r =>
    Array.from(r.cells || []).slice(0, 30).map(c => (c.innerText || "").trim().slice(0, 240))));
return {text: text, links: links, tables: tables, url: location.href, title: document.title};
"""


@dataclass
class PluginContext:
    """Контекст исполнения локальной функции: папки, брокер разрешений, стоп-сигнал,
    пути драйверов браузеров, белый список приложений и настройки поиска."""
    task_dir: Path
    revision_tag: str
    work_dir: Optional[Path] = None
    broker: Any = None
    stop_event: Any = None
    browser_driver_paths: Optional[Dict[str, str]] = None
    allowed_applications: Dict[str, str] = field(default_factory=dict)
    search_backend: str = "auto"
    search_proxy: str = ""


class LocalPlugin:
    plugin_id = "abstract"
    title = "Абстрактный плагин"
    description = ""

    def function_specs(self):
        raise NotImplementedError

    def execute(self, function_name, arguments, context):
        raise NotImplementedError

    def cleanup(self):
        pass


def _safe_file_name(raw_name, default_suffix):
    candidate = Path(str(raw_name or "")).name.strip() or f"file{default_suffix}"
    if not Path(candidate).suffix:
        candidate += default_suffix
    return candidate


def _finite_number(value, label):
    number = float(value)
    if not math.isfinite(number) or abs(number) > _MAX_COORDINATE:
        raise ValueError(f"Недопустимое число в поле {label}: {value}")
    return number


# =====================================================================
# AutoCAD
# =====================================================================

class AutoCADPlugin(LocalPlugin):
    plugin_id = "autocad"
    title = "AutoCAD (локальный COM-мост)"
    description = ("Подключается к установленному AutoCAD (не LT), строит примитивы и сохраняет "
                   "чертёж .dwg в папке задачи. Требует pywin32 и полный AutoCAD.")

    _DRAW_DESCRIPTION = (
        "Создаёт НОВЫЙ чертёж в локальном AutoCAD, выполняет список действий и сохраняет его в .dwg в папке "
        "задачи. Для исправления чертежа передай ПОЛНЫЙ набор действий заново. Координаты в миллиметрах. "
        "Виды действий: line{start,end}; circle{center,radius}; arc{center,radius,start_angle_deg,end_angle_deg}; "
        "polyline{points,closed}; rectangle{corner1,corner2}; text{position,text,height}; layer{name,color}. "
        "У геометрического действия можно добавить layer и color (ACI 0..256).")

    def function_specs(self):
        return [
            {"name": "autocad_info",
             "description": "Проверяет, установлен ли AutoCAD и запущен ли он. Ничего не изменяет.",
             "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
             "strict": True},
            {"name": "autocad_draw", "description": self._DRAW_DESCRIPTION,
             "parameters": {
                 "type": "object",
                 "properties": {
                     "file_name": {"type": "string", "description": "Имя файла .dwg"},
                     "actions": {"type": "array", "items": {
                         "type": "object",
                         "properties": {
                             "kind": {"type": "string",
                                      "enum": ["line", "circle", "arc", "polyline", "rectangle", "text", "layer"]},
                             "params": {"type": "object"}},
                         "required": ["kind", "params"]}}},
                 "required": ["file_name", "actions"], "additionalProperties": False},
             "strict": True},
        ]

    def execute(self, function_name, arguments, context):
        try:
            if function_name == "autocad_info":
                return self._info()
            if function_name == "autocad_draw":
                return self._draw(arguments, context)
            return {"ok": False, "error": f"Неизвестная функция AutoCAD: {function_name}"}
        except Exception as exc:
            logger().exception("AutoCAD: непредвиденная ошибка выполнения %s", function_name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _import_com():
        import pythoncom  # noqa: F401
        import pywintypes
        import win32com.client
        return pythoncom, pywintypes, win32com.client

    def _info(self):
        try:
            pythoncom, pywintypes, win32_client = self._import_com()
        except ImportError as exc:
            return {"ok": False, "error": f"pywin32 не установлен: {exc}. Выполните: pip install pywin32"}
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"AutoCAD.Application"):
                installed = True
        except OSError:
            installed = False
        pythoncom.CoInitialize()
        try:
            try:
                app = win32_client.GetActiveObject("AutoCAD.Application")
                doc = app.ActiveDocument
                return {"ok": True, "installed": True, "running": True, "version": str(app.Version),
                        "active_document": str(doc.Name), "entity_count": int(doc.ModelSpace.Count)}
            except pywintypes.com_error:
                return {"ok": True, "installed": installed, "running": False,
                        "hint": "AutoCAD не запущен; autocad_draw запустит его автоматически."}
        finally:
            pythoncom.CoUninitialize()

    @staticmethod
    def _connect(win32_client):
        try:
            return win32_client.GetActiveObject("AutoCAD.Application")
        except Exception:
            logger().info("AutoCAD не запущен — запускаю через COM Dispatch")
            return win32_client.Dispatch("AutoCAD.Application")

    @staticmethod
    def _point(win32_client, pythoncom, coordinates, dims):
        if not isinstance(coordinates, (list, tuple)) or len(coordinates) not in (2, 3):
            raise ValueError(f"Ожидались координаты [x,y] или [x,y,z], получено: {coordinates}")
        values = [_finite_number(c, "coordinates") for c in coordinates]
        if dims == 3 and len(values) == 2:
            values.append(0.0)
        if dims == 2:
            values = values[:2]
        return win32_client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, values)

    def _apply_action(self, doc, win32_client, pythoncom, action):
        kind = str(action.get("kind", "")).lower()
        params = action.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("params должен быть объектом")
        entity = None
        if kind == "layer":
            layer_name = str(params.get("name", "")).strip()
            if not layer_name:
                raise ValueError("У слоя пустое имя")
            layer = doc.Layers.Add(layer_name)
            if "color" in params:
                layer.Color = int(params["color"])
            return 0
        if kind == "line":
            entity = doc.ModelSpace.AddLine(
                self._point(win32_client, pythoncom, params.get("start"), 3),
                self._point(win32_client, pythoncom, params.get("end"), 3))
        elif kind == "circle":
            entity = doc.ModelSpace.AddCircle(
                self._point(win32_client, pythoncom, params.get("center"), 3),
                _finite_number(params.get("radius"), "radius"))
        elif kind == "arc":
            entity = doc.ModelSpace.AddArc(
                self._point(win32_client, pythoncom, params.get("center"), 3),
                _finite_number(params.get("radius"), "radius"),
                math.radians(_finite_number(params.get("start_angle_deg"), "start_angle_deg")),
                math.radians(_finite_number(params.get("end_angle_deg"), "end_angle_deg")))
        elif kind == "polyline":
            raw_points = params.get("points")
            if not isinstance(raw_points, (list, tuple)) or len(raw_points) < 2:
                raise ValueError("polyline требует минимум 2 точки")
            flat = []
            for pair in raw_points:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise ValueError(f"Точка полилинии должна быть [x,y]: {pair}")
                flat.extend(_finite_number(c, "points") for c in pair)
            entity = doc.ModelSpace.AddLightWeightPolyline(
                win32_client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat))
            if params.get("closed"):
                entity.Closed = True
        elif kind == "rectangle":
            c1 = params.get("corner1")
            c2 = params.get("corner2")
            if not (isinstance(c1, (list, tuple)) and isinstance(c2, (list, tuple))
                    and len(c1) >= 2 and len(c2) >= 2):
                raise ValueError("rectangle требует corner1 и corner2 вида [x,y]")
            x1, y1 = _finite_number(c1[0], "corner1"), _finite_number(c1[1], "corner1")
            x2, y2 = _finite_number(c2[0], "corner2"), _finite_number(c2[1], "corner2")
            entity = doc.ModelSpace.AddLightWeightPolyline(
                win32_client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                     [x1, y1, x2, y1, x2, y2, x1, y2]))
            entity.Closed = True
        elif kind == "text":
            text_value = str(params.get("text", ""))
            if not text_value:
                raise ValueError("У текста пустое содержимое")
            height = _finite_number(params.get("height", 2.5), "height")
            if height <= 0:
                raise ValueError("Высота текста должна быть положительной")
            entity = doc.ModelSpace.AddText(
                text_value, self._point(win32_client, pythoncom, params.get("position"), 3), height)
        else:
            raise ValueError(f"Неизвестный вид действия: {kind}")
        if entity is not None:
            layer_name = str(params.get("layer", "")).strip()
            if layer_name:
                doc.Layers.Add(layer_name)
                entity.Layer = layer_name
            if "color" in params:
                entity.Color = int(params["color"])
        return 1

    def _draw(self, arguments, context):
        actions = arguments.get("actions")
        if not isinstance(actions, list) or not actions:
            return {"ok": False, "error": "actions должен быть непустым массивом действий"}
        if len(actions) > _MAX_DRAW_ACTIONS:
            return {"ok": False, "error": f"Слишком много действий ({len(actions)}); максимум {_MAX_DRAW_ACTIONS}"}
        target_name = _safe_file_name(arguments.get("file_name"), ".dwg")
        if Path(target_name).suffix.lower() != ".dwg":
            target_name += ".dwg"
        target_path = context.task_dir / target_name
        try:
            pythoncom, pywintypes, win32_client = self._import_com()
        except ImportError as exc:
            return {"ok": False, "error": f"pywin32 не установлен: {exc}. Выполните: pip install pywin32"}
        pythoncom.CoInitialize()
        try:
            app = self._connect(win32_client)
            app.Visible = True
            doc = app.Documents.Add()
            created_count = 0
            failures = []
            for action_index, action in enumerate(actions):
                if not isinstance(action, dict):
                    failures.append({"index": action_index, "error": "действие должно быть объектом"})
                    continue
                try:
                    created_count += self._apply_action(doc, win32_client, pythoncom, action)
                except Exception as exc:
                    failures.append({"index": action_index, "kind": action.get("kind"),
                                     "error": str(exc)[:300]})
            if created_count == 0:
                return {"ok": False, "error": "Ни один примитив не создан", "failures": failures}
            if target_path.exists():
                target_path.unlink()
            doc.SaveAs(str(target_path))
            revision_copy = target_path.with_name(
                f"{target_path.stem}_{context.revision_tag}{target_path.suffix}")
            shutil.copy2(target_path, revision_copy)
            app.ZoomExtents()
            result = {"ok": not failures, "file": str(target_path),
                      "revision_copy": str(revision_copy),
                      "entities_created": created_count,
                      "model_space_count": int(doc.ModelSpace.Count),
                      "autocad_version": str(app.Version), "failures": failures}
            logger().info("AutoCAD: создано примитивов %d, сохранено %s (ошибок действий: %d)",
                          created_count, target_path, len(failures))
            return result
        except pywintypes.com_error as exc:
            logger().error("AutoCAD COM-ошибка: %s", exc)
            return {"ok": False, "error": f"Ошибка COM AutoCAD: {str(exc)[:400]}. "
                                          "Проверьте, что установлен полный AutoCAD (LT не поддерживает COM)."}
        except Exception as exc:
            logger().exception("AutoCAD: непредвиденная ошибка построения")
            return {"ok": False, "error": f"Ошибка построения: {exc}"}
        finally:
            pythoncom.CoUninitialize()


# =====================================================================
# Файлы (рабочая папка + папка задачи, вне — только с разрешения пользователя)
# =====================================================================

class FilesystemPlugin(LocalPlugin):
    plugin_id = "local_files"
    title = "Файлы (рабочая папка, доступ по разрешению)"
    description = ("Чтение/запись/копирование/удаление файлов и просмотр папок. Внутри рабочей папки и папки "
                   "задачи — свободно; вне их — программа спросит разрешение у пользователя.")

    def function_specs(self):
        path_param = {"type": "object",
                      "properties": {"path": {"type": "string",
                                              "description": "Путь относительно рабочей папки или абсолютный"}},
                      "required": ["path"], "additionalProperties": False}
        return [
            {"name": "save_text_file",
             "description": "Сохраняет текстовый артефакт (UTF-8) в папке текущей задачи. Возвращает путь и размер.",
             "parameters": {"type": "object",
                            "properties": {"file_name": {"type": "string"},
                                           "content": {"type": "string"}},
                            "required": ["file_name", "content"], "additionalProperties": False},
             "strict": True},
            {"name": "list_task_files",
             "description": "Список файлов в папке текущей задачи с размерами.",
             "parameters": {"type": "object", "properties": {}, "required": [],
                            "additionalProperties": False}, "strict": True},
            {"name": "list_directory",
             "description": "Список файлов и подпапок указанной папки. Вне рабочей папки требуется разрешение.",
             "parameters": path_param, "strict": True},
            {"name": "read_text_file",
             "description": "Читает текстовый файл (UTF-8/CP1251). Вне рабочей папки требуется разрешение.",
             "parameters": path_param, "strict": True},
            {"name": "write_text_file",
             "description": "Записывает текстовый файл (UTF-8, перезапись). Вне рабочей папки требуется разрешение.",
             "parameters": {"type": "object",
                            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                            "required": ["path", "content"], "additionalProperties": False},
             "strict": True},
            {"name": "create_directory",
             "description": "Создаёт папку (включая родительские). Вне рабочей папки требуется разрешение.",
             "parameters": path_param, "strict": True},
            {"name": "copy_file",
             "description": "Копирует файл. Вне рабочей папки требуется разрешение на источник и/или назначение.",
             "parameters": {"type": "object",
                            "properties": {"source": {"type": "string"},
                                           "destination": {"type": "string"}},
                            "required": ["source", "destination"], "additionalProperties": False},
             "strict": True},
            {"name": "delete_file",
             "description": "Удаляет файл (не папку). Вне рабочей папки требуется разрешение.",
             "parameters": path_param, "strict": True},
        ]

    def _resolve(self, raw_path, context):
        text = str(raw_path or "").strip()
        if not text:
            raise ValueError("Путь не задан")
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = (context.work_dir or context.task_dir) / candidate
        return candidate.resolve()

    def _permit(self, operation, path, context):
        if context.broker is not None:
            return context.broker.check(operation, path)
        roots = [context.task_dir.resolve()]
        if context.work_dir:
            roots.append(context.work_dir.resolve())
        if any(path.is_relative_to(root) for root in roots):
            return True, "в рабочей папке"
        return False, "Работа вне рабочей папки запрещена (брокер разрешений недоступен)."

    def execute(self, function_name, arguments, context):
        try:
            if function_name == "save_text_file":
                content = str(arguments.get("content", ""))
                if len(content) > _MAX_TEXT_FILE_CHARS:
                    return {"ok": False,
                            "error": f"Содержимое превышает лимит {_MAX_TEXT_FILE_CHARS} символов"}
                file_path = context.task_dir / _safe_file_name(arguments.get("file_name"), ".txt")
                file_path.write_text(content, encoding="utf-8")
                logger().info("Артефакт задачи сохранён: %s (%d байт)",
                              file_path, file_path.stat().st_size)
                return {"ok": True, "file": str(file_path),
                        "bytes": file_path.stat().st_size}

            if function_name == "list_task_files":
                entries = []
                for item in sorted(context.task_dir.iterdir()):
                    if item.is_file():
                        entries.append({"name": item.name, "bytes": item.stat().st_size})
                return {"ok": True, "files": entries}

            if function_name == "list_directory":
                target = self._resolve(arguments.get("path"), context)
                allowed, reason = self._permit("просмотр папки", target, context)
                if not allowed:
                    return {"ok": False, "error": reason, "path": str(target)}
                if not target.is_dir():
                    return {"ok": False, "error": f"Папка не найдена: {target}"}
                all_items = list(target.iterdir())
                entries = []
                for item in sorted(all_items)[:_LIST_ENTRY_LIMIT]:
                    entries.append({"name": item.name, "is_dir": item.is_dir(),
                                    "bytes": item.stat().st_size if item.is_file() else 0})
                logger().info("Просмотр папки разрешён (%s): %s", reason, target)
                return {"ok": True, "path": str(target), "entries": entries,
                        "truncated": len(all_items) > _LIST_ENTRY_LIMIT}

            if function_name == "read_text_file":
                target = self._resolve(arguments.get("path"), context)
                allowed, reason = self._permit("чтение файла", target, context)
                if not allowed:
                    return {"ok": False, "error": reason, "path": str(target)}
                if not target.is_file():
                    return {"ok": False, "error": f"Файл не найден: {target}"}
                if target.stat().st_size > _MAX_READ_BYTES:
                    return {"ok": False,
                            "error": f"Файл слишком большой (> {_MAX_READ_BYTES} байт)"}
                raw = target.read_bytes()
                if b"\x00" in raw[:4096]:
                    return {"ok": False, "error": "Файл двоичный, текстовое чтение невозможно"}
                used_encoding = None
                text = None
                for encoding in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
                    try:
                        text = raw.decode(encoding)
                        used_encoding = encoding
                        break
                    except (UnicodeDecodeError, LookupError):
                        continue
                if text is None:
                    return {"ok": False, "error": "Не удалось определить кодировку файла"}
                truncated = len(text) > _READ_CHAR_LIMIT
                logger().info("Чтение файла разрешено (%s): %s", reason, target)
                return {"ok": True, "path": str(target), "encoding": used_encoding,
                        "chars": len(text), "content": text[:_READ_CHAR_LIMIT],
                        "truncated": truncated}

            if function_name == "write_text_file":
                target = self._resolve(arguments.get("path"), context)
                allowed, reason = self._permit("запись файла", target, context)
                if not allowed:
                    return {"ok": False, "error": reason, "path": str(target)}
                content = str(arguments.get("content", ""))
                if len(content) > _MAX_TEXT_FILE_CHARS:
                    return {"ok": False,
                            "error": f"Содержимое превышает лимит {_MAX_TEXT_FILE_CHARS} символов"}
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                logger().info("Запись файла разрешена (%s): %s (%d байт)",
                              reason, target, target.stat().st_size)
                return {"ok": True, "path": str(target),
                        "bytes": target.stat().st_size}

            if function_name == "create_directory":
                target = self._resolve(arguments.get("path"), context)
                allowed, reason = self._permit("создание папки", target, context)
                if not allowed:
                    return {"ok": False, "error": reason, "path": str(target)}
                target.mkdir(parents=True, exist_ok=True)
                logger().info("Создание папки разрешено (%s): %s", reason, target)
                return {"ok": True, "path": str(target)}

            if function_name == "copy_file":
                source = self._resolve(arguments.get("source"), context)
                destination = self._resolve(arguments.get("destination"), context)
                allowed_src, reason_src = self._permit("чтение файла (копирование)", source, context)
                if not allowed_src:
                    return {"ok": False, "error": reason_src, "path": str(source)}
                if destination.is_dir():
                    destination = destination / source.name
                allowed_dst, reason_dst = self._permit("запись файла (копирование)",
                                                       destination, context)
                if not allowed_dst:
                    return {"ok": False, "error": reason_dst, "path": str(destination)}
                if not source.is_file():
                    return {"ok": False, "error": f"Источник не найден: {source}"}
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                logger().info("Копирование разрешено (%s; %s): %s -> %s",
                              reason_src, reason_dst, source, destination)
                return {"ok": True, "source": str(source),
                        "destination": str(destination),
                        "bytes": destination.stat().st_size}

            if function_name == "delete_file":
                target = self._resolve(arguments.get("path"), context)
                allowed, reason = self._permit("удаление файла", target, context)
                if not allowed:
                    return {"ok": False, "error": reason, "path": str(target)}
                if not target.is_file():
                    return {"ok": False,
                            "error": f"Файл не найден (удаляются только файлы): {target}"}
                target.unlink()
                logger().info("Удаление файла разрешено (%s): %s", reason, target)
                return {"ok": True, "path": str(target)}

            return {"ok": False,
                    "error": f"Неизвестная функция файлового плагина: {function_name}"}
        except Exception as exc:
            logger().exception("Файловая операция %s завершилась ошибкой", function_name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# =====================================================================
# Браузеры (Selenium)
# =====================================================================

class BrowserPlugin(LocalPlugin):
    plugin_id = "browsers"
    title = "Браузеры (Edge, Opera, Firefox, Яндекс)"
    description = ("Открывает страницы в установленном браузере, читает содержимое, извлекает текст, ссылки и "
                   "таблицы, кликает по CSS-селектору. Требуется selenium; для Opera/Яндекс может понадобиться "
                   "chromedriver соответствующей версии (путь задаётся в Настройках).")

    def __init__(self):
        self._driver = None
        self._active_browser = None

    def function_specs(self):
        return [
            {"name": "browser_open",
             "description": ("Открывает URL в выбранном браузере (закрывает предыдущую сессию). Возвращает url "
                             "и title. Браузер должен быть установлен на ПК."),
             "parameters": {"type": "object",
                            "properties": {
                                "browser": {"type": "string",
                                            "enum": ["edge", "opera", "firefox", "yandex"]},
                                "url": {"type": "string",
                                        "description": "http:// или https:// адрес"}},
                            "required": ["browser", "url"], "additionalProperties": False},
             "strict": True},
            {"name": "browser_extract",
             "description": ("Извлекает с текущей страницы видимый текст, все ссылки (text+href) и таблицы "
                             "(массив строк/ячеек). Данные ограничены по объёму."),
             "parameters": {"type": "object", "properties": {}, "required": [],
                            "additionalProperties": False}, "strict": True},
            {"name": "browser_click",
             "description": ("Кликает по первому элементу, найденному CSS-селектором, на текущей странице. "
                             "Возвращает новые url/title."),
             "parameters": {"type": "object",
                            "properties": {"css_selector": {"type": "string"}},
                            "required": ["css_selector"], "additionalProperties": False},
             "strict": True},
            {"name": "browser_close",
             "description": "Закрывает текущую сессию браузера.",
             "parameters": {"type": "object", "properties": {}, "required": [],
                            "additionalProperties": False}, "strict": True},
        ]

    def cleanup(self):
        self._quit()

    def _quit(self):
        if self._driver is not None:
            try:
                self._driver.quit()
                logger().info("Сессия браузера (%s) закрыта", self._active_browser)
            except Exception as exc:
                logger().error("Ошибка закрытия браузера: %s", exc)
            finally:
                self._driver = None
                self._active_browser = None

    @staticmethod
    def _find_binary(browser):
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates: List[Path] = []
        if browser == "edge":
            candidates = [Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                          Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"]
        elif browser == "firefox":
            candidates = [Path(pf) / "Mozilla Firefox" / "firefox.exe",
                          Path(pf86) / "Mozilla Firefox" / "firefox.exe"]
        elif browser == "yandex":
            candidates = [Path(local) / "Yandex" / "YandexBrowser" / "Application" / "browser.exe"]
        elif browser == "opera":
            if local:
                versioned = sorted(glob.glob(str(Path(local) / "Programs" / "Opera" / "*" / "opera.exe")),
                                   reverse=True)
                candidates.extend(Path(p) for p in versioned)
                candidates.append(Path(local) / "Programs" / "Opera" / "opera.exe")
            candidates.append(Path(pf) / "Opera" / "opera.exe")
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        return None

    def _start_driver(self, browser, context):
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options as ChromeOptions
            from selenium.webdriver.chrome.service import Service as ChromeService
            from selenium.webdriver.edge.options import Options as EdgeOptions
            from selenium.webdriver.edge.service import Service as EdgeService
            from selenium.webdriver.firefox.options import Options as FirefoxOptions
            from selenium.webdriver.firefox.service import Service as FirefoxService
        except ImportError as exc:
            raise RuntimeError(f"Не установлен selenium ({exc}). Выполните: pip install selenium") from exc
        driver_path = str((context.browser_driver_paths or {}).get(browser, "") or "").strip()
        if driver_path and not Path(driver_path).is_file():
            raise RuntimeError(f"Указанный путь к драйверу не найден: {driver_path}")
        binary = self._find_binary(browser)
        if browser in ("opera", "yandex") and not binary:
            raise RuntimeError(f"{_BROWSER_TITLES[browser]} не найден на ПК. Установите браузер.")
        if browser == "edge":
            options = EdgeOptions()
            if binary:
                options.binary_location = binary
            service = EdgeService(driver_path) if driver_path else EdgeService()
            driver = webdriver.Edge(options=options, service=service)
        elif browser == "firefox":
            options = FirefoxOptions()
            if binary:
                options.binary_location = binary
            service = FirefoxService(driver_path) if driver_path else FirefoxService()
            driver = webdriver.Firefox(options=options, service=service)
        else:
            options = ChromeOptions()
            if binary:
                options.binary_location = binary
            options.add_argument("--no-first-run")
            options.add_argument("--no-default-browser-check")
            service = ChromeService(driver_path) if driver_path else ChromeService()
            driver = webdriver.Chrome(options=options, service=service)
        driver.set_page_load_timeout(45)
        driver.set_script_timeout(30)
        return driver

    def execute(self, function_name, arguments, context):
        try:
            if function_name == "browser_open":
                browser = str(arguments.get("browser", "")).lower()
                url = str(arguments.get("url", "")).strip()
                if browser not in _BROWSER_TITLES:
                    return {"ok": False,
                            "error": f"Неизвестный браузер: {browser}. Доступны: edge, opera, firefox, yandex."}
                if not (url.startswith("http://") or url.startswith("https://")):
                    return {"ok": False, "error": "URL должен начинаться с http:// или https://"}
                self._quit()
                try:
                    driver = self._start_driver(browser, context)
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}
                except Exception as exc:
                    hint = ""
                    if browser in ("opera", "yandex"):
                        hint = (" Для Opera/Яндекс нужен chromedriver той же версии Chromium, что и браузер; "
                                "укажите путь к драйверу в Настройках.")
                    logger().error("Не удалось запустить браузер %s: %s", browser, exc)
                    return {"ok": False,
                            "error": f"Не удалось запустить {_BROWSER_TITLES[browser]}: {str(exc)[:400]}.{hint}"}
                self._driver = driver
                self._active_browser = browser
                try:
                    driver.get(url)
                except Exception as exc:
                    logger().error("Таймаут/ошибка загрузки %s: %s", url, exc)
                    return {"ok": False,
                            "error": f"Страница не загрузилась за 45 с или ошибка перехода: {str(exc)[:300]}",
                            "url": url}
                logger().info("Браузер %s открыл %s", browser, driver.current_url)
                return {"ok": True, "browser": browser,
                        "url": driver.current_url, "title": driver.title}

            if function_name == "browser_extract":
                if self._driver is None:
                    return {"ok": False,
                            "error": "Нет открытой страницы. Сначала вызовите browser_open."}
                try:
                    data = self._driver.execute_script(_EXTRACT_SCRIPT) or {}
                except Exception as exc:
                    return {"ok": False,
                            "error": f"Не удалось извлечь содержимое страницы: {str(exc)[:300]}"}
                text = str(data.get("text", ""))
                links = []
                for entry in (data.get("links") or []):
                    if isinstance(entry, dict):
                        links.append({"text": str(entry.get("text", ""))[:160],
                                      "href": str(entry.get("href", ""))})
                    if len(links) >= 200:
                        break
                tables: List[List[List[str]]] = []
                for table in (data.get("tables") or [])[:10]:
                    rows = []
                    for row in (table or [])[:60]:
                        rows.append([str(cell)[:240] for cell in (row or [])[:25]])
                    tables.append(rows)
                logger().info("Извлечено со страницы %s: текст %d симв., ссылок %d, таблиц %d",
                              data.get("url", "?"), len(text), len(links), len(tables))
                return {"ok": True,
                        "url": str(data.get("url", self._driver.current_url)),
                        "title": str(data.get("title", "")),
                        "text": text[:20000],
                        "text_truncated": len(text) > 20000,
                        "links": links, "tables": tables}

            if function_name == "browser_click":
                if self._driver is None:
                    return {"ok": False,
                            "error": "Нет открытой страницы. Сначала вызовите browser_open."}
                selector = str(arguments.get("css_selector", "")).strip()
                if not selector:
                    return {"ok": False, "error": "css_selector пуст"}
                try:
                    from selenium.webdriver.common.by import By
                    element = self._driver.find_element(By.CSS_SELECTOR, selector)
                    element.click()
                except Exception as exc:
                    return {"ok": False,
                            "error": f"Клик не выполнен (элемент не найден или не кликабелен): {str(exc)[:300]}"}
                logger().info("Клик по селектору %s, текущий url %s",
                              selector, self._driver.current_url)
                return {"ok": True, "url": self._driver.current_url,
                        "title": self._driver.title}

            if function_name == "browser_close":
                self._quit()
                return {"ok": True}

            return {"ok": False,
                    "error": f"Неизвестная функция браузерного плагина: {function_name}"}
        except Exception as exc:
            logger().exception("Браузерная операция %s завершилась ошибкой", function_name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# =====================================================================
# Веб-поиск через ddgs (DuckDuckGo, Google, Yandex, Bing и др.)
# =====================================================================

def _ddgs_search(query: str, max_results: int, backend: str = "auto",
                 proxy: Optional[str] = None) -> List[Dict[str, str]]:
    """Поиск через ddgs. backend: 'auto', 'duckduckgo', 'google', 'yandex', 'duckduckgo,google' и т.п."""
    try:
        from ddgs import DDGS
    except ImportError as exc:
        raise ImportError(f"ddgs не установлена: {exc}") from exc

    kwargs = {"timeout": 20}
    if proxy:
        kwargs["proxy"] = proxy
    ddgs = DDGS(**kwargs)

    raw_results = ddgs.text(
        query,
        region="ru-ru",
        safesearch="moderate",
        max_results=max_results,
        backend=backend,
    )
    results: List[Dict[str, str]] = []
    for item in raw_results or []:
        if not isinstance(item, dict):
            continue
        results.append({
            "title": str(item.get("title", ""))[:200],
            "url": str(item.get("href") or item.get("url") or ""),
            "snippet": str(item.get("body") or item.get("snippet") or "")[:400],
        })
    return results


class WebSearchPlugin(LocalPlugin):
    plugin_id = "web_search_local"
    title = "Веб-поиск (DuckDuckGo / Google / Yandex, без API-ключа)"
    description = ("Поиск в интернете через библиотеку ddgs. Поддерживает backend "
                   "duckduckgo, google, yandex или их комбинацию; работает через прокси "
                   "(http/https/socks5). Возвращает title, url, snippet.")

    def function_specs(self):
        return [
            {"name": "web_search",
             "description": ("Ищет в интернете через ddgs. backend выбирается в настройках "
                             "(duckduckgo, google, yandex, auto). Возвращает список результатов "
                             "(title, url, snippet). Для чтения конкретной страницы используйте fetch_url."),
             "parameters": {"type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "Поисковый запрос"},
                                "max_results": {"type": "integer",
                                                "description": f"Количество результатов (1..{_MAX_SEARCH_RESULTS})"}},
                            "required": ["query"], "additionalProperties": False},
             "strict": True},
        ]

    def execute(self, function_name, arguments, context):
        if function_name != "web_search":
            return {"ok": False, "error": f"Неизвестная функция плагина web_search_local: {function_name}"}
        query = str(arguments.get("query", "")).strip()
        if not query:
            return {"ok": False, "error": "Пустой поисковый запрос"}
        try:
            max_results = int(arguments.get("max_results") or 10)
        except (TypeError, ValueError):
            max_results = 10
        max_results = max(1, min(max_results, _MAX_SEARCH_RESULTS))

        if context.stop_event is not None and context.stop_event.is_set():
            return {"ok": False, "error": "Операция отменена пользователем"}

        backend = (context.search_backend or "auto").strip() or "auto"
        proxy = (context.search_proxy or "").strip() or None

        try:
            results = _ddgs_search(query, max_results, backend=backend, proxy=proxy)
        except ImportError as exc:
            logger().error("web_search: не установлена библиотека ddgs: %s", exc)
            return {"ok": False, "error": f"Не установлена ddgs: {exc}. Выполните: pip install -U ddgs"}
        except Exception as exc:
            exc_name = type(exc).__name__
            if "Ratelimit" in exc_name or "429" in str(exc):
                logger().warning("web_search: rate limit (%s) при backend=%s", exc_name, backend)
                return {"ok": False, "error": f"Поисковый backend ограничил частоту ({exc_name}). "
                                              f"Смените backend в настройках или добавьте прокси."}
            logger().exception("web_search: непредвиденная ошибка (backend=%s)", backend)
            return {"ok": False, "error": f"{exc_name}: {exc}"}

        logger().info("web_search: запрос «%s», backend=%s, получено %d результатов",
                      query[:120], backend, len(results))
        return {"ok": True, "query": query, "backend": backend, "results": results}


# =====================================================================
# Локальная загрузка URL (httpx + BeautifulSoup)
# =====================================================================

def _fetch_url_content(url: str, max_chars: int) -> Dict[str, Any]:
    try:
        import httpx
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise RuntimeError(f"Не установлены httpx/beautifulsoup4: {exc}") from exc
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "ru,en;q=0.8"}
    with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        response = client.get(url, headers=headers)
        response.raise_for_status()
    content = response.content[:_MAX_FETCH_BYTES]
    ctype = (response.headers.get("content-type") or "").lower()
    if "html" in ctype or "xml" in ctype or not ctype:
        soup = BeautifulSoup(content, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        title = soup.title.get_text(strip=True) if soup.title else ""
        text = soup.get_text("\n", strip=True)
        text = re.sub(r"\n{3,}", "\n\n", text)
        links = []
        for anchor in soup.find_all("a", href=True)[:200]:
            links.append({"text": anchor.get_text(" ", strip=True)[:160], "href": anchor["href"]})
        tables: List[List[List[str]]] = []
        for table in soup.find_all("table")[:10]:
            rows = []
            for tr in table.find_all("tr")[:80]:
                cells = [cell.get_text(" ", strip=True)[:240]
                         for cell in tr.find_all(["td", "th"])[:30]]
                if cells:
                    rows.append(cells)
            if rows:
                tables.append(rows)
        return {"url": str(response.url), "status_code": response.status_code,
                "content_type": ctype, "title": title,
                "text": text[:max_chars], "truncated": len(text) > max_chars,
                "links": links, "tables": tables}
    return {"url": str(response.url), "status_code": response.status_code,
            "content_type": ctype, "bytes": len(content),
            "note": "не HTML/текст — содержимое не разбиралось"}


class FetchUrlPlugin(LocalPlugin):
    plugin_id = "fetch_url_local"
    title = "Fetch URL (локально, httpx)"
    description = ("Загружает содержимое URL через httpx и извлекает заголовок, текст, ссылки и таблицы. "
                   "Работает независимо от LLM-провайдера.")

    def function_specs(self):
        return [
            {"name": "fetch_url",
             "description": ("Загружает страницу по URL и возвращает title, текст (до 100 000 симв.), ссылки "
                             "и таблицы. Для сложных страниц (JS, антибот) используйте browser_open/browser_extract."),
             "parameters": {"type": "object",
                            "properties": {"url": {"type": "string",
                                                   "description": "http:// или https:// адрес"}},
                            "required": ["url"], "additionalProperties": False},
             "strict": True},
        ]

    def execute(self, function_name, arguments, context):
        if function_name != "fetch_url":
            return {"ok": False, "error": f"Неизвестная функция плагина fetch_url_local: {function_name}"}
        url = str(arguments.get("url", "")).strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return {"ok": False, "error": "URL должен начинаться с http:// или https://"}
        if context.stop_event is not None and context.stop_event.is_set():
            return {"ok": False, "error": "Операция отменена пользователем"}
        try:
            result = _fetch_url_content(url, _MAX_FETCH_TEXT)
        except RuntimeError as exc:
            logger().error("fetch_url: %s", exc)
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            logger().exception("fetch_url: непредвиденная ошибка")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        logger().info("fetch_url: %s (HTTP %s, %s)", url, result.get("status_code"),
                      result.get("content_type", ""))
        result["ok"] = True
        return result


# =====================================================================
# Запуск разрешённых приложений
# =====================================================================

class ApplicationsPlugin(LocalPlugin):
    plugin_id = "applications"
    title = "Запуск разрешённых приложений"
    description = ("Запускает ТОЛЬКО приложения из белого списка (Настройки → Приложения). Позволяет передавать "
                   "аргументы, задавать рабочую папку, ждать завершения и захватывать stdout/stderr.")

    def function_specs(self):
        return [
            {"name": "app_list_allowed",
             "description": "Возвращает список приложений из белого списка (то, что агенту разрешено запускать).",
             "parameters": {"type": "object", "properties": {}, "required": [],
                            "additionalProperties": False}, "strict": True},
            {"name": "app_launch",
             "description": ("Запускает разрешённое приложение по имени из белого списка. Если wait_seconds>0 — "
                             "ждёт завершения и возвращает код выхода; при capture_output=true — захватывает "
                             "stdout/stderr."),
             "parameters": {"type": "object",
                            "properties": {
                                "name": {"type": "string",
                                         "description": "Имя приложения из белого списка"},
                                "args": {"type": "array",
                                         "items": {"type": "string"},
                                         "description": "Аргументы командной строки"},
                                "wait_seconds": {"type": "integer",
                                                 "description": "Сколько секунд ждать завершения (0 — не ждать)"},
                                "capture_output": {"type": "boolean",
                                                   "description": "Захватывать stdout/stderr"},
                                "working_dir": {"type": "string",
                                                "description": "Рабочая папка (по умолчанию папка задачи)"}},
                            "required": ["name"], "additionalProperties": False},
             "strict": True},
        ]

    def execute(self, function_name, arguments, context):
        try:
            if function_name == "app_list_allowed":
                apps = context.allowed_applications or {}
                if not apps:
                    return {"ok": True, "apps": [],
                            "hint": "Белый список пуст: добавьте приложения в Настройки → Приложения."}
                return {"ok": True,
                        "apps": [{"name": name, "path": path}
                                 for name, path in sorted(apps.items())]}

            if function_name == "app_launch":
                name = str(arguments.get("name", "")).strip()
                if not name:
                    return {"ok": False, "error": "Не задано имя приложения"}
                apps = context.allowed_applications or {}
                if name not in apps:
                    available = sorted(apps.keys()) or ["(пусто)"]
                    return {"ok": False,
                            "error": f"Приложение '{name}' отсутствует в белом списке. Доступны: {available}"}
                exe_path = Path(apps[name])
                if not exe_path.is_file():
                    return {"ok": False, "error": f"Файл приложения не найден: {exe_path}"}
                raw_args = arguments.get("args") or []
                if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
                    return {"ok": False, "error": "args должен быть массивом строк"}
                try:
                    wait_seconds = int(arguments.get("wait_seconds") or 0)
                except (TypeError, ValueError):
                    wait_seconds = 0
                wait_seconds = max(0, min(wait_seconds, 3600))
                capture = bool(arguments.get("capture_output"))
                working_dir_raw = str(arguments.get("working_dir", "")).strip()
                if working_dir_raw:
                    wd = Path(working_dir_raw)
                    if not wd.is_absolute():
                        wd = context.task_dir / wd
                    wd = wd.resolve()
                    if not wd.is_dir():
                        return {"ok": False, "error": f"Рабочая папка не найдена: {wd}"}
                else:
                    wd = context.task_dir
                if context.stop_event is not None and context.stop_event.is_set():
                    return {"ok": False, "error": "Операция отменена пользователем"}
                popen_kwargs: Dict[str, Any] = {
                    "args": [str(exe_path), *raw_args],
                    "cwd": str(wd),
                    "shell": False,
                }
                if capture:
                    popen_kwargs.update({"stdout": subprocess.PIPE,
                                         "stderr": subprocess.PIPE,
                                         "text": True,
                                         "encoding": "utf-8",
                                         "errors": "replace"})
                if os.name == "nt":
                    popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
                try:
                    proc = subprocess.Popen(**popen_kwargs)
                except Exception as exc:
                    logger().exception("Не удалось запустить приложение '%s'", name)
                    return {"ok": False, "error": f"Ошибка запуска: {exc}"}
                logger().info("Запущено приложение '%s' (pid %s): %s %s",
                              name, proc.pid, exe_path, raw_args)
                result: Dict[str, Any] = {"ok": True, "app_name": name, "pid": proc.pid,
                                          "path": str(exe_path), "cwd": str(wd)}
                if wait_seconds > 0:
                    try:
                        if capture:
                            stdout, stderr = proc.communicate(timeout=wait_seconds)
                            result["stdout"] = (stdout or "")[:_MAX_APP_OUTPUT]
                            result["stderr"] = (stderr or "")[:_MAX_APP_OUTPUT]
                        else:
                            proc.wait(timeout=wait_seconds)
                        result["exit_code"] = proc.returncode
                        result["waited_seconds"] = wait_seconds
                    except subprocess.TimeoutExpired:
                        result["timeout"] = True
                        result["note"] = (f"Процесс не завершился за {wait_seconds} с; "
                                          f"продолжает работать (pid {proc.pid}).")
                return result

            return {"ok": False,
                    "error": f"Неизвестная функция плагина applications: {function_name}"}
        except Exception as exc:
            logger().exception("Ошибка в плагине applications, функция %s", function_name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# =====================================================================
# Реестр плагинов
# =====================================================================

class PluginRegistry:
    def __init__(self):
        self.local_plugins: Dict[str, LocalPlugin] = {}
        self.load_errors: List[str] = []
        self._function_owner: Dict[str, LocalPlugin] = {}
        self.reload()

    def cleanup(self):
        for plugin in self.local_plugins.values():
            try:
                plugin.cleanup()
            except Exception as exc:
                logger().error("Ошибка cleanup плагина %s: %s", plugin.plugin_id, exc)

    def reload(self):
        self.cleanup()
        self.local_plugins = {}
        self.load_errors = []
        self._function_owner = {}
        builtin = (AutoCADPlugin(), FilesystemPlugin(), BrowserPlugin(),
                   WebSearchPlugin(), FetchUrlPlugin(), ApplicationsPlugin())
        for plugin in builtin:
            self._register(plugin)
        USER_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
        for plugin_file in sorted(USER_PLUGINS_DIR.glob("*.py")):
            if plugin_file.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    f"studio_user_plugin_{plugin_file.stem}", plugin_file)
                if spec is None or spec.loader is None:
                    raise ImportError("не удалось создать загрузчик модуля")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                found = False
                for attribute in vars(module).values():
                    if (isinstance(attribute, type)
                            and issubclass(attribute, LocalPlugin)
                            and attribute is not LocalPlugin
                            and attribute.__module__ == module.__name__):
                        self._register(attribute())
                        found = True
                if not found:
                    self.load_errors.append(
                        f"{plugin_file.name}: не найден наследник LocalPlugin")
            except Exception as exc:
                logger().exception("Ошибка загрузки пользовательского плагина %s",
                                   plugin_file.name)
                self.load_errors.append(f"{plugin_file.name}: {exc}")
        logger().info("Плагины загружены: %s; ошибок: %d",
                      ", ".join(self.local_plugins) or "—", len(self.load_errors))

    def _register(self, plugin: LocalPlugin):
        if plugin.plugin_id in self.local_plugins:
            self.load_errors.append(f"{plugin.plugin_id}: дубликат plugin_id, плагин пропущен")
            return
        for spec in plugin.function_specs():
            if spec["name"] in self._function_owner:
                self.load_errors.append(
                    f"{plugin.plugin_id}: функция {spec['name']} уже занята, плагин пропущен")
                return
        self.local_plugins[plugin.plugin_id] = plugin
        for spec in plugin.function_specs():
            self._function_owner[spec["name"]] = plugin

    def build_tool_specs(self, enabled_server_ids: List[str],
                         enabled_plugin_ids: List[str]) -> List[Dict[str, Any]]:
        specs: List[Dict[str, Any]] = []
        for tool_id in enabled_server_ids or []:
            if tool_id:
                logger().info("Серверный инструмент '%s' проигнорирован: используются только локальные.", tool_id)
        for plugin_id in enabled_plugin_ids:
            plugin = self.local_plugins.get(plugin_id)
            if plugin is None:
                logger().warning("Плагин '%s' включён в настройках, но не зарегистрирован", plugin_id)
                continue
            for spec in plugin.function_specs():
                tool_spec: Dict[str, Any] = {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": spec["description"],
                        "parameters": spec["parameters"],
                    },
                }
                if spec.get("strict"):
                    tool_spec["function"]["strict"] = True
                specs.append(tool_spec)
        return specs

    def execute_function(self, function_name: str, arguments: Dict[str, Any],
                         context: PluginContext) -> Dict[str, Any]:
        owner = self._function_owner.get(function_name)
        if owner is None:
            return {"ok": False, "error": f"Локальная функция {function_name} не зарегистрирована"}
        started_at = time.monotonic()
        logger().info("Локальный вызов %s (плагин %s)", function_name, owner.plugin_id)
        try:
            result = owner.execute(function_name, arguments, context)
            if not isinstance(result, dict):
                result = {"ok": True, "result": result}
        except Exception as exc:
            logger().exception("Локальная функция %s завершилась исключением", function_name)
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        logger().info("Локальный вызов %s завершён за %.1f с, ok=%s",
                      function_name, time.monotonic() - started_at, result.get("ok"))
        return result


def describe_arguments(raw_arguments: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw_arguments or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Аргументы функции не являются корректным JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Аргументы функции должны быть JSON-объектом")
    return parsed
