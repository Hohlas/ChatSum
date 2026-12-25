"""One runtime bootstrap and validation report path (Task 11).

The entry point loads the secrets file once, builds the service `Config` and
the core `CoreConfig` via `main.new_core(model_config_file=...)`, and reports
configuration errors through one path. `Config.from_env`, `main.new_core()` and
`main.load_env_config` stay as compatibility seams for tests/tools.
"""

from __future__ import annotations

import os

from service.config import Config


def _load_env_file_once() -> None:
    try:
        from dotenv import load_dotenv
    except Exception:
        return
    path = os.environ.get("CHATSUM_ENV_FILE", "/etc/chatsum/chatsum.env")
    load_dotenv(path, override=False)


def report_config_errors(errors) -> None:
    errors = list(errors or ())
    if not errors:
        return
    print("\n❌ Ошибки конфигурации:")
    for error in errors:
        print(f"   • {error}")
    raise SystemExit(1)


def build_runtime(env=None, settings_file=None, model_config_file=None):
    """Build `(Config, CoreConfig)` once and validate both layers."""
    if env is None:
        _load_env_file_once()
        cfg = Config.from_env(None, settings_file=settings_file)
        validation_env = None
    else:
        cfg = Config.from_env(env, settings_file=settings_file)
        validation_env = env
    import main
    core = main.new_core(model_config_file=model_config_file)
    errors = list(cfg.validate() or ())
    errors.extend(main.validate_config(
        env=validation_env, model_config_file=model_config_file) or ())
    report_config_errors(errors)
    main._check_llm_key_chars(core)
    return cfg, core
