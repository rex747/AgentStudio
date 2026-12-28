"""Пример пользовательского плагина: статистика текста.

Положите свой .py файл в папку plugins_user, унаследуйте LocalPlugin,
задайте plugin_id/title/description, function_specs() и execute().
Затем в программе: Плагины -> Обновить плагины.
"""
from app.plugins import LocalPlugin, PluginContext


class TextStatsPlugin(LocalPlugin):
    plugin_id = "text_stats"
    title = "Статистика текста (пример)"
    description = "Считает символы, слова и строки в переданном тексте. Пример пользовательского плагина."

    def function_specs(self):
        return [{
            "name": "text_stats",
            "description": "Возвращает количество символов, слов и строк текста.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            "strict": True,
        }]

    def execute(self, function_name, arguments, context: PluginContext):
        if function_name != "text_stats":
            return {"ok": False, "error": f"Неизвестная функция: {function_name}"}
        text = str(arguments.get("text", ""))
        return {"ok": True, "characters": len(text), "words": len(text.split()), "lines": len(text.splitlines())}
