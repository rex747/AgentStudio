"""Точка входа Perplexity Agent Studio (Windows 10/11, Python 3.10+)."""
from __future__ import annotations

import ctypes
import sys


def _fail(title: str, text: str) -> None:
    """Показывает критическую ошибку даже если GUI-библиотеки не установлены."""
    try:
        import tkinter.messagebox as messagebox
        messagebox.showerror(title, text)
    except Exception:
        pass
    if hasattr(ctypes, "windll"):
        try:
            ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)
        except Exception:
            pass


def main() -> None:
    if sys.version_info < (3, 10):
        _fail("Требуется Python 3.10+", "Установите Python 3.10 или новее и повторите запуск.")
        return
    from app.core import LicenseManager, SettingsStore, setup_logging
    log = setup_logging()
    try:
        if sys.platform == "win32":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        from app.plugins import PluginRegistry
        from app.ui import App
        settings = SettingsStore()
        licenses = LicenseManager()
        registry = PluginRegistry()
        app = App(settings, licenses, registry)
        app.mainloop()
    except ImportError as exc:
        log.exception("Не установлены зависимости")
        _fail("Не установлены зависимости",
              "Выполните: pip install -r requirements.txt\n\n" + str(exc))
    except Exception as exc:
        log.exception("Критическая ошибка запуска")
        _fail("Ошибка запуска", str(exc))


if __name__ == "__main__":
    main()
