"""Исключения графического драйвера."""


class DisplayServerError(RuntimeError):
    """Ошибка неподдерживаемого или недоступного графического сервера."""


class ActionExecutionError(RuntimeError):
    """Ошибка выполнения действия в интерфейсе."""
