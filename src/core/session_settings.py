"""Read download settings safely from UI, persisted settings, or session snapshot."""

import threading


OUTPUT_MODES = {"both": "Видео и аудио", "video": "Только видео", "audio": "Только аудио"}


def output_mode(app):
    """Use a frozen mode in workers, even when the next queue is being edited."""
    settings = getattr(app, "download_settings_snapshot", None) if threading.current_thread() is not threading.main_thread() else None
    if not isinstance(settings, dict) or "output_mode" not in settings:
        settings = getattr(app, "settings", None)
    value = settings.get("output_mode") if isinstance(settings, dict) else None
    return value if isinstance(value, str) and value in OUTPUT_MODES else "both"


def session_setting(app, name):
    """Return a setting without making worker threads depend on Tk variables."""
    snapshot = getattr(app, "download_settings_snapshot", None)
    settings = getattr(app, "settings", {})

    if threading.current_thread() is not threading.main_thread():
        if isinstance(snapshot, dict) and name in snapshot:
            return snapshot[name]
        if isinstance(settings, dict) and name in settings:
            return settings[name]
        raise KeyError(f"Session setting is unavailable: {name}")

    variable = getattr(app, name, None)
    if variable is not None and hasattr(variable, "get"):
        try:
            return variable.get()
        except Exception:
            pass

    if isinstance(settings, dict) and name in settings:
        return settings[name]
    if isinstance(snapshot, dict) and name in snapshot:
        return snapshot[name]
    raise AttributeError(f"Setting is unavailable: {name}")
