"""ChatSumBot application object and handler registration (step 4d).

`ChatSumBot` owns all mutable runtime state (Telegram/HTTP clients, scheduler,
config, LLM provider/model selection, key rotation). One instance is created in
main()/run_once.run() and passed explicitly; there is no module-level singleton.

The extracted implementation clusters (llm_service, analysis, summary_core,
topics, schedule, commands, resume_cache, message_ops) are imported here and
bound onto ChatSumBot as instance methods. Nothing here imports main.py.
"""
import asyncio
import os
import uuid

from telethon import events

from chatsum import telegram_bootstrap
from chatsum.analysis import (
    process_chat_command,
    run_analysis,
    run_analysis_retried,
    scheduled_analysis_job,
)
from chatsum.chunking import chunk_overlap_for
from chatsum.commands import (
    TOPIC_COMMAND_PUBLIC_RE,
    TOPIC_COMMAND_RE,
    _command_source,
    _deny_topic_command,
    _dispatch_topic_command,
    _model_choice_reply,
    _run_model_command,
    apply_model_choice_by_number,
    apply_reasoning_choice_by_number,
    format_model_menu,
    format_reasoning_menu,
    handle_add_excluded_command,
    handle_add_priority_command,
    handle_config_command,
    handle_copy_command,
    handle_help_command,
    handle_model_choice_number,
    handle_model_command,
    handle_reload_config_command,
    handle_remove_excluded_command,
    handle_remove_priority_command,
    handle_sch_command,
    handle_sch_list_command,
    handle_set_model_command,
    handle_set_provider_command,
    handle_show_excluded_command,
    handle_show_model_command,
    handle_show_priority_command,
    handle_show_prompt_command,
    handle_sum_command,
    handle_topic_command,
    handle_topic_command_incoming,
    handle_unsch_command,
    sender_is_results_admin,
)
from chatsum.config_api import (
    _config_errors_or_exit,
    _is_actions_mode,
    load_api_keys,
    load_google_api_keys,
    load_prompt_from_file,
    load_users_from_file,
)
from chatsum.constants import (
    ALLOWED_LLM_PROVIDERS,
    DEFAULT_CHUNK_MAX_CHARS,
    LLM_KEY_ENV_BASE,
)
from chatsum.llm_service import (
    _check_google_key_chars,
    _check_llm_key_chars,
    _execute_single_key_request,
    _persist_llm_provider,
    _provider_runtime_model,
    _rebuild_llm_clients,
    _rebuild_provider_client,
    apply_model_selection,
    create_google_client,
    create_llm_client,
    create_nvidia_client,
    create_opencode_client,
    create_openrouter_client,
    create_tokenharbor_client,
    execute_gemini_request,
    get_active_llm_client,
    get_active_llm_key_masked,
    get_current_google_api_key,
    get_current_llm_api_key,
    get_google_key_cursor,
    get_llm_key_cursor,
    get_model_generation_config,
    load_model_config,
    model_display_label,
    provider_display_name,
    provider_reasoning_effort,
    provider_temperature,
    reasoning_display,
    refresh_model_config,
    rotate_google_api_key,
    rotate_llm_api_key,
    save_model_config,
    save_reasoning_effort,
    select_google_api_key_for_new_analysis,
    set_google_api_key_index,
    set_google_key_cursor,
    set_llm_api_key_index,
    set_llm_key_cursor,
)
from chatsum.message_ops import (
    _send_telegram_single,
    _send_telegram_summary_parts,
    collect_messages,
    optimize_messages,
    send_summary_message,
)
from chatsum.resume_cache import (
    _resume_cache_prune,
    resume_cache_drop,
    resume_cache_lookup,
    resume_cache_store,
    resume_cache_store_messages,
    resume_cache_take_messages,
)
from chatsum.schedule import (
    _schedule_add_slot,
    _schedule_list_text,
    _schedule_remove_chat,
    load_schedule,
    reload_schedule,
    save_schedule,
    schedule_free_slot,
    schedule_listing_text,
    schedule_period_from_parsed,
)
from chatsum.summary_core import (
    create_summary,
    estimate_chunk_request_chars,
    estimate_total_ai_processing_seconds,
)
from chatsum.textutil import _parse_suffixes, parse_chat_command_args
from chatsum.topics import (
    _drop_topic_command,
    command_home_topic,
    fetch_results_topic_titles,
    get_or_create_topic,
    is_results_topic_message,
    resolve_topic_chat,
    topic_command_context,
)


class ChatSumBot:
    """Application object owning all mutable runtime state (step 4c):
    Telegram/HTTP clients, scheduler, config, LLM provider/model selection,
    key-rotation state and provider clients.

    One instance is created in main()/run_once.run() and passed explicitly;
    there is no module-level singleton.
    """

    @classmethod
    def from_env(cls):
        """Build the application object from env + MODEL_CONFIG.txt.

        Replaces the former import-time bootstrap: active provider, per-provider
        parameters, API keys, rotation indices and provider clients. All LLM
        state lives on the instance, never at module level.
        """
        bot = cls()

        # ── Runtime objects (step 4c): constructed here, never at import ──
        # Telethon touches the current event loop while constructing the client
        # (loop property -> get_running_loop()). On Python 3.14 implicit loop
        # creation was removed, so ensure a loop exists before construction.
        telegram_bootstrap.ensure_event_loop()
        bot.config_lock = asyncio.Lock()
        # Config file paths live on the instance so tests/modes can redirect them.
        bot.EXCLUDED_USERS_FILE = 'EXCLUDED_USERS.txt'
        bot.PRIORITY_USERS_FILE = 'PRIORITY_USERS.txt'
        bot.PROMPT_FILE = 'PROMPT.txt'
        bot.MODEL_CONFIG_FILE = 'MODEL_CONFIG.txt'
        bot.SCHEDULE_FILE = 'SCHEDULE.txt'

        # Telegram identity / destination.
        bot.API_ID = int(os.getenv('TELEGRAM_API_ID'))
        bot.API_HASH = os.getenv('TELEGRAM_API_HASH')
        bot.PHONE = os.getenv('TELEGRAM_PHONE')
        _dest = os.getenv('TELEGRAM_GROUP_ID', 'me')
        if _dest != 'me':
            try:
                _dest = int(_dest)
            except ValueError:
                print(f"⚠️  Неверный формат TELEGRAM_GROUP_ID: {_dest}")
                print("   Использую 'Избранное' вместо канала")
                _dest = 'me'
        bot.RESULTS_DESTINATION = _dest

        bot.telegram_client = telegram_bootstrap.create_telegram_client(
            bot.API_ID, bot.API_HASH, _is_actions_mode())
        bot.http_client = telegram_bootstrap.create_http_client()
        bot.scheduler = telegram_bootstrap.create_scheduler()
        bot.OPENCODE_SESSION_ID = str(uuid.uuid4())

        # Chunking / timing constants (tests reassign per-instance).
        bot.CHUNK_MAX_CHARS = DEFAULT_CHUNK_MAX_CHARS
        bot.CHUNK_OVERLAP_CHARS = chunk_overlap_for(DEFAULT_CHUNK_MAX_CHARS)
        bot.CHUNK_DELAY_SECONDS = 10
        bot.CHUNK_REDRIVE_PAUSE_SEC = 15
        bot.MIN_AFFORDABLE_OUTPUT_TOKENS = 2000
        bot.MAX_SERVER_ROTATIONS = 3
        bot.FULL_CIRCLE_FAIL_PAUSE_SEC = 60
        bot.SERVER_OVERLOAD_PAUSE_SEC = 60
        bot.RESULTS_ADMIN_CACHE_SEC = 600

        # In-memory runtime state.
        bot._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
        bot._REASONING_CHOICE_PENDING = {
            'chat_id': None, 'provider': None, 'model': None, 'expires_at': 0.0,
        }
        bot._RESULTS_ADMIN_CACHE = {}
        bot._resume_cache = {}

        # Filtering config loaded from files.
        bot.EXCLUDED_USERS = load_users_from_file(bot.EXCLUDED_USERS_FILE)
        bot.PRIORITY_USERS = load_users_from_file(bot.PRIORITY_USERS_FILE)
        bot.ANALYSIS_PROMPT = load_prompt_from_file(bot.PROMPT_FILE)

        provider = os.getenv('LLM_PROVIDER', 'google').strip().lower() or 'google'
        if provider not in ALLOWED_LLM_PROVIDERS:
            print(f"⚠️ Неверное значение LLM_PROVIDER={provider}, использую google")
            provider = 'google'
        bot.LLM_PROVIDER = provider
        bot.GOOGLE_API_KEY = os.getenv('GOOGLE_API_KEY', '').strip()
        bot.OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '').strip()
        bot.NVIDIA_API_KEY = os.getenv('NVIDIA_API_KEY', '').strip()
        bot.OPENCODE_API_KEY = os.getenv('OPENCODE_GO_API_KEY', '').strip()
        bot.TOKENHARBOR_API_KEY = os.getenv('TOKENHARBOR_API_KEY', '').strip()
        bot.GEMINI_DEFAULT_MODEL = os.getenv('GEMINI_MODEL', '').strip()
        bot.OPENROUTER_DEFAULT_MODEL = os.getenv('OPENROUTER_MODEL', '').strip()
        bot.NVIDIA_DEFAULT_MODEL = os.getenv('NVIDIA_MODEL', '').strip()
        bot.OPENCODE_DEFAULT_MODEL = os.getenv('OPENCODE_MODEL', '').strip()
        bot.TOKENHARBOR_DEFAULT_MODEL = os.getenv('TOKENHARBOR_MODEL', '').strip()
        if not bot.GEMINI_DEFAULT_MODEL:
            _fallback_model = os.getenv('MODEL', '').strip()
            if _fallback_model:
                bot.GEMINI_DEFAULT_MODEL = _fallback_model
        bot.GEMINI_REASONING_EFFORT = os.getenv('GEMINI_REASONING_EFFORT', '').strip().lower()
        bot.GEMINI_CHUNK_MAX_CHARS = os.getenv('GEMINI_CHUNK_MAX_CHARS', '').strip()
        bot.GEMINI_TEMPERATURE_STR = os.getenv('GEMINI_TEMPERATURE', '0').strip()
        bot.OPENROUTER_REASONING_EFFORT = os.getenv('OPENROUTER_REASONING_EFFORT', '').strip().lower()
        bot.OPENROUTER_CHUNK_MAX_CHARS = os.getenv('OPENROUTER_CHUNK_MAX_CHARS', '').strip()
        bot.OPENROUTER_TEMPERATURE_STR = os.getenv('OPENROUTER_TEMPERATURE', '0').strip()
        bot.NVIDIA_REASONING_EFFORT = os.getenv('NVIDIA_REASONING_EFFORT', '').strip().lower()
        bot.NVIDIA_CHUNK_MAX_CHARS = os.getenv('NVIDIA_CHUNK_MAX_CHARS', '').strip()
        bot.NVIDIA_TEMPERATURE_STR = os.getenv('NVIDIA_TEMPERATURE', '0').strip()
        bot.OPENCODE_REASONING_EFFORT = os.getenv('OPENCODE_REASONING_EFFORT', '').strip().lower()
        bot.OPENCODE_CHUNK_MAX_CHARS = os.getenv('OPENCODE_CHUNK_MAX_CHARS', '').strip()
        bot.OPENCODE_TEMPERATURE_STR = os.getenv('OPENCODE_TEMPERATURE', '0').strip()
        bot.TOKENHARBOR_REASONING_EFFORT = os.getenv('TOKENHARBOR_REASONING_EFFORT', '').strip().lower()
        bot.TOKENHARBOR_CHUNK_MAX_CHARS = os.getenv('TOKENHARBOR_CHUNK_MAX_CHARS', '').strip()
        bot.TOKENHARBOR_TEMPERATURE_STR = os.getenv('TOKENHARBOR_TEMPERATURE', '0').strip()

        def _temp(raw, label):
            try:
                return float(raw)
            except ValueError:
                print(f"⚠️ Неверное значение {label}={raw}, использую 0")
                return 0.0

        bot.GEMINI_TEMPERATURE = _temp(bot.GEMINI_TEMPERATURE_STR, 'GEMINI_TEMPERATURE')
        bot.OPENROUTER_TEMPERATURE = _temp(bot.OPENROUTER_TEMPERATURE_STR, 'OPENROUTER_TEMPERATURE')
        bot.NVIDIA_TEMPERATURE = _temp(bot.NVIDIA_TEMPERATURE_STR, 'NVIDIA_TEMPERATURE')
        bot.OPENCODE_TEMPERATURE = _temp(bot.OPENCODE_TEMPERATURE_STR, 'OPENCODE_TEMPERATURE')
        bot.TOKENHARBOR_TEMPERATURE = _temp(bot.TOKENHARBOR_TEMPERATURE_STR, 'TOKENHARBOR_TEMPERATURE')

        bot.GOOGLE_API_KEYS = load_google_api_keys()
        bot.current_google_key_index = 0
        bot.google_analysis_counter = 0
        if (not bot.GOOGLE_API_KEYS and not bot.OPENROUTER_API_KEY
                and not bot.NVIDIA_API_KEY and not bot.OPENCODE_API_KEY
                and not bot.TOKENHARBOR_API_KEY):
            print("⚠️  ВНИМАНИЕ: Не найден ни один LLM-ключ (GOOGLE_API_KEY* / OPENROUTER_API_KEY / "
                  "NVIDIA_API_KEY / OPENCODE_GO_API_KEY / TOKENHARBOR_API_KEY)!")
        bot.LLM_API_KEYS = {prov: load_api_keys(base)
                            for prov, base in LLM_KEY_ENV_BASE.items()}
        bot.current_llm_key_index = {prov: 0 for prov in LLM_KEY_ENV_BASE}
        bot.llm_key_cursor = {prov: 0 for prov in LLM_KEY_ENV_BASE}
        bot.PROGRESS_HOOK = None
        bot.google_client = bot.create_google_client(bot.get_current_google_api_key())
        bot.openrouter_client = bot.create_openrouter_client()
        bot.nvidia_client = bot.create_nvidia_client()
        bot.opencode_client = bot.create_opencode_client()
        bot.tokenharbor_client = bot.create_tokenharbor_client()
        try:
            bot.CURRENT_MODEL, bot.USE_REASONING, bot.USE_HTML_EXPORT = \
                bot.load_model_config(bot.MODEL_CONFIG_FILE)
        except Exception:
            pass
        return bot


    def load_env_config(self):
        """Валидирует окружение. Вызывается из main() (VPS) и из run_once.py (preflight)."""
        _config_errors_or_exit()
        self._check_llm_key_chars()


# ── Bind extracted helpers onto the application object (step 4c/4d) ─────────
# State-using helpers take `self` and are bound here as real instance methods
# (run_once.py calls them through `bot`).
ChatSumBot.create_google_client = create_google_client
ChatSumBot.create_llm_client = create_llm_client
ChatSumBot.provider_display_name = provider_display_name
ChatSumBot.provider_reasoning_effort = provider_reasoning_effort
ChatSumBot.provider_temperature = provider_temperature
ChatSumBot.reasoning_display = reasoning_display
ChatSumBot.model_display_label = model_display_label
ChatSumBot.get_model_generation_config = get_model_generation_config
ChatSumBot._provider_runtime_model = _provider_runtime_model
ChatSumBot._persist_llm_provider = _persist_llm_provider
ChatSumBot.apply_model_selection = apply_model_selection
ChatSumBot.load_model_config = load_model_config
ChatSumBot.refresh_model_config = refresh_model_config
ChatSumBot.save_model_config = save_model_config
ChatSumBot.save_reasoning_effort = save_reasoning_effort
ChatSumBot.create_openrouter_client = create_openrouter_client
ChatSumBot.create_nvidia_client = create_nvidia_client
ChatSumBot.create_opencode_client = create_opencode_client
ChatSumBot.create_tokenharbor_client = create_tokenharbor_client
ChatSumBot._rebuild_llm_clients = _rebuild_llm_clients
ChatSumBot._rebuild_provider_client = _rebuild_provider_client
ChatSumBot.get_current_google_api_key = get_current_google_api_key
ChatSumBot.get_current_llm_api_key = get_current_llm_api_key
ChatSumBot.get_active_llm_client = get_active_llm_client
ChatSumBot.get_active_llm_key_masked = get_active_llm_key_masked
ChatSumBot.set_llm_api_key_index = set_llm_api_key_index
ChatSumBot.rotate_llm_api_key = rotate_llm_api_key
ChatSumBot.get_llm_key_cursor = get_llm_key_cursor
ChatSumBot.set_llm_key_cursor = set_llm_key_cursor
ChatSumBot.set_google_api_key_index = set_google_api_key_index
ChatSumBot.rotate_google_api_key = rotate_google_api_key
ChatSumBot.select_google_api_key_for_new_analysis = select_google_api_key_for_new_analysis
ChatSumBot.get_google_key_cursor = get_google_key_cursor
ChatSumBot.set_google_key_cursor = set_google_key_cursor
ChatSumBot.execute_gemini_request = execute_gemini_request
ChatSumBot._execute_single_key_request = _execute_single_key_request
ChatSumBot._check_google_key_chars = _check_google_key_chars
ChatSumBot._check_llm_key_chars = _check_llm_key_chars
ChatSumBot.get_or_create_topic = get_or_create_topic
ChatSumBot.fetch_results_topic_titles = fetch_results_topic_titles
ChatSumBot.resolve_topic_chat = resolve_topic_chat
ChatSumBot.is_results_topic_message = is_results_topic_message
ChatSumBot.topic_command_context = topic_command_context
ChatSumBot.command_home_topic = command_home_topic
ChatSumBot._drop_topic_command = _drop_topic_command
ChatSumBot.optimize_messages = optimize_messages
ChatSumBot.collect_messages = collect_messages
ChatSumBot.create_summary = create_summary
ChatSumBot.estimate_chunk_request_chars = estimate_chunk_request_chars
ChatSumBot.estimate_total_ai_processing_seconds = estimate_total_ai_processing_seconds
ChatSumBot.process_chat_command = process_chat_command
ChatSumBot.run_analysis = run_analysis
ChatSumBot.run_analysis_retried = run_analysis_retried
ChatSumBot.scheduled_analysis_job = scheduled_analysis_job
ChatSumBot.send_summary_message = send_summary_message
ChatSumBot._send_telegram_summary_parts = _send_telegram_summary_parts
ChatSumBot._send_telegram_single = _send_telegram_single
ChatSumBot.schedule_listing_text = schedule_listing_text
ChatSumBot._model_choice_reply = _model_choice_reply
ChatSumBot._deny_topic_command = _deny_topic_command
ChatSumBot.sender_is_results_admin = sender_is_results_admin
ChatSumBot._schedule_list_text = _schedule_list_text
ChatSumBot._command_source = _command_source
ChatSumBot.resume_cache_lookup = resume_cache_lookup
ChatSumBot.resume_cache_store = resume_cache_store
ChatSumBot.resume_cache_drop = resume_cache_drop
ChatSumBot.resume_cache_store_messages = resume_cache_store_messages
ChatSumBot.resume_cache_take_messages = resume_cache_take_messages
ChatSumBot._resume_cache_prune = _resume_cache_prune
# Command handlers (step 4d).
ChatSumBot._dispatch_topic_command = _dispatch_topic_command
ChatSumBot._run_model_command = _run_model_command
ChatSumBot.apply_model_choice_by_number = apply_model_choice_by_number
ChatSumBot.apply_reasoning_choice_by_number = apply_reasoning_choice_by_number
ChatSumBot.format_model_menu = format_model_menu
ChatSumBot.format_reasoning_menu = format_reasoning_menu
ChatSumBot.handle_config_command = handle_config_command
ChatSumBot.handle_copy_command = handle_copy_command
ChatSumBot.handle_model_choice_number = handle_model_choice_number
ChatSumBot.handle_model_command = handle_model_command
ChatSumBot.handle_reload_config_command = handle_reload_config_command
ChatSumBot.handle_sch_command = handle_sch_command
ChatSumBot.handle_set_model_command = handle_set_model_command
ChatSumBot.handle_set_provider_command = handle_set_provider_command
ChatSumBot.handle_show_model_command = handle_show_model_command
ChatSumBot.handle_sum_command = handle_sum_command
ChatSumBot.handle_topic_command = handle_topic_command
ChatSumBot.handle_topic_command_incoming = handle_topic_command_incoming
ChatSumBot.handle_unsch_command = handle_unsch_command
ChatSumBot.handle_show_excluded_command = handle_show_excluded_command
ChatSumBot.handle_show_priority_command = handle_show_priority_command
ChatSumBot.handle_show_prompt_command = handle_show_prompt_command
ChatSumBot.handle_add_excluded_command = handle_add_excluded_command
ChatSumBot.handle_remove_excluded_command = handle_remove_excluded_command
ChatSumBot.handle_add_priority_command = handle_add_priority_command
ChatSumBot.handle_remove_priority_command = handle_remove_priority_command
ChatSumBot.handle_help_command = handle_help_command
ChatSumBot.handle_sch_list_command = handle_sch_list_command
# Schedule helpers (step 4d).
ChatSumBot._schedule_add_slot = _schedule_add_slot
ChatSumBot._schedule_remove_chat = _schedule_remove_chat
ChatSumBot.reload_schedule = reload_schedule
# Pure helpers that run_once.py calls through the instance (no per-call state).
ChatSumBot.load_schedule = staticmethod(load_schedule)
ChatSumBot.save_schedule = staticmethod(save_schedule)
ChatSumBot._parse_suffixes = staticmethod(_parse_suffixes)
ChatSumBot.parse_chat_command_args = staticmethod(parse_chat_command_args)
ChatSumBot.schedule_period_from_parsed = staticmethod(schedule_period_from_parsed)
ChatSumBot.schedule_free_slot = staticmethod(schedule_free_slot)


def register_handlers(bot):
    """Bind ChatSumBot handler methods to the application's Telegram client.

    All 22 handlers are methods bound here (step 4c). Registration order follows
    the original source order of the decorators.
    """
    bot.telegram_client.add_event_handler(
        bot.handle_config_command,
        events.NewMessage(outgoing=True, pattern=r'^/config'))
    bot.telegram_client.add_event_handler(
        bot.handle_show_model_command,
        events.NewMessage(outgoing=True, pattern=r'^/show_model'))
    bot.telegram_client.add_event_handler(
        bot.handle_set_model_command,
        events.NewMessage(outgoing=True, pattern=r'^/set_model\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_set_provider_command,
        events.NewMessage(outgoing=True, pattern=r'^/set_provider\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_model_command,
        events.NewMessage(outgoing=True, pattern=r'^/models?(?:\s+(\d+))?\s*$'))
    bot.telegram_client.add_event_handler(
        bot.handle_model_choice_number,
        events.NewMessage(outgoing=True, pattern=r'^\s*(\d{1,2})\s*$'))
    bot.telegram_client.add_event_handler(
        bot.handle_reload_config_command,
        events.NewMessage(outgoing=True, pattern=r'^/reload_config'))
    bot.telegram_client.add_event_handler(
        bot.handle_topic_command,
        events.NewMessage(outgoing=True, pattern=TOPIC_COMMAND_RE))
    bot.telegram_client.add_event_handler(
        bot.handle_topic_command_incoming,
        events.NewMessage(incoming=True, pattern=TOPIC_COMMAND_PUBLIC_RE))
    bot.telegram_client.add_event_handler(
        bot.handle_sum_command,
        events.NewMessage(outgoing=True, pattern=r'^/sum'))
    bot.telegram_client.add_event_handler(
        bot.handle_copy_command,
        events.NewMessage(outgoing=True, pattern=r'^/copy'))
    bot.telegram_client.add_event_handler(
        bot.handle_sch_command,
        events.NewMessage(outgoing=True, pattern=r'^/sch\s+\d'))
    bot.telegram_client.add_event_handler(
        bot.handle_unsch_command,
        events.NewMessage(outgoing=True, pattern=r'^/unsch$'))
    # Handlers migrated from module-level decorators (step 4c).
    bot.telegram_client.add_event_handler(
        bot.handle_show_excluded_command,
        events.NewMessage(outgoing=True, pattern=r'^/show_excluded'))
    bot.telegram_client.add_event_handler(
        bot.handle_show_priority_command,
        events.NewMessage(outgoing=True, pattern=r'^/show_priority'))
    bot.telegram_client.add_event_handler(
        bot.handle_show_prompt_command,
        events.NewMessage(outgoing=True, pattern=r'^/show_prompt'))
    bot.telegram_client.add_event_handler(
        bot.handle_add_excluded_command,
        events.NewMessage(outgoing=True, pattern=r'^/add_excluded\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_remove_excluded_command,
        events.NewMessage(outgoing=True, pattern=r'^/remove_excluded\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_add_priority_command,
        events.NewMessage(outgoing=True, pattern=r'^/add_priority\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_remove_priority_command,
        events.NewMessage(outgoing=True, pattern=r'^/remove_priority\s+(.+)'))
    bot.telegram_client.add_event_handler(
        bot.handle_help_command,
        events.NewMessage(outgoing=True, pattern=r'^/help'))
    bot.telegram_client.add_event_handler(
        bot.handle_sch_list_command,
        events.NewMessage(outgoing=True, pattern=r'^/sch_list$'))

