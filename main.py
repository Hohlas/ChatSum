"""ChatSum entry point (VPS mode).

Thin entry point: the application object `ChatSumBot` lives in `chatsum.app`,
the implementation clusters live in `chatsum.*` modules. Importing this module
keeps the VPS import-time config bootstrap (ensure private.txt, fail fast on
invalid configuration); `python main.py` starts the long-lived userbot.

Module-level names are re-exported from chatsum.* so existing callers/tests keep
working without importing the modules directly (the names themselves are not
duplicated: this file only imports them).
"""
import os
import asyncio
import math
import random
import re
import shutil
import time
from collections import Counter
from telethon import events
from openai import AsyncOpenAI, AuthenticationError, APIConnectionError, APIStatusError
from dotenv import load_dotenv
import json
import uuid
from datetime import datetime, timedelta, timezone
from telegraph import Telegraph
from telegraph.exceptions import RetryAfterError
from telegraph.utils import html_to_nodes
from apscheduler.triggers.cron import CronTrigger

from chatsum import telegram_bootstrap
from chatsum.telegram_bootstrap import _safe_delete_event
from chatsum.constants import (
    MD_BOLD_RE,
    MD_ITALIC_RE,
    MD_LINK_RE,
    MSK,
    LLM_KEY_ENV_BASE,
    ALLOWED_LLM_PROVIDERS,
    PROVIDER_BASE_URL,
    PROVIDER_DISPLAY,
    ALLOWED_REASONING_EFFORTS,
    MODEL_CHOICES,
    MODEL_CHOICE_TTL_SEC,
    REASONING_CHOICES,
    REASONING_LABELS,
    MODEL_COMMAND_RE,
    PROVIDER_BLOCK_HEADERS,
    ACTIVE_SECTION_HEADER,
    ACTIVE_SECTION_TITLE,
    MODEL_KEYS,
    MIN_MESSAGE_LENGTH,
    NOISE_PATTERNS,
    DEFAULT_CHUNK_MAX_CHARS,
    DEFAULT_CHUNK_OVERLAP_CHARS,
    DEFAULT_CHUNK_OVERLAP_MAX_RATIO,
    REBALANCE_MIN_SHARE,
    RESUME_CACHE_TTL_SEC,
    RESUME_CACHE_MAX_ENTRIES,
    RETRY_MAX_ATTEMPTS,
    RETRY_PAUSE_SEC,
)
from chatsum.textutil import (
    _parse_suffixes,
    parse_chat_command_args,
    safe_str,
    plural_days,
    plural_hours,
    source_chat_greeting,
    plural_messages,
    plural_stages,
    format_period_text,
    format_timedelta_short,
    build_processed_label,
    mask_api_key,
    _format_pause_sec,
    _short_err,
    trim_text_for_telegram,
    telegraph_slug,
    _escape_attr,
    _escape_html_text,
)
from chatsum import llm_keys
from chatsum import messages as messages_core
from chatsum.messages import (
    is_noise_message,
    get_sender_name,
    count_messages_with_urls,
    _message_sort_key,
)
from chatsum.chunking import (
    chunk_overlap_for,
    _chunk_fingerprint,
    estimate_message_json_size,
    estimate_messages_size,
    take_overlap_tail,
    rebalance_last_two_chunks,
    split_messages_by_chars,
    split_summary_into_parts,
)
from chatsum.llm_diagnostics import (
    extract_api_error_message,
    is_quota_exceeded_error,
    _affordable_output_tokens,
    is_payment_required_error,
    _retry_to_seconds,
    _short_retry_delay,
    _retry_from_message,
    _log_response_headers,
    format_api_error_diagnostic,
    format_server_overload_diagnostic,
    format_quota_diagnostic,
    should_rotate_key_for_error,
    _is_timeout_text,
    _is_connection_error,
    is_transient_server_error,
    is_quota_rate_limit,
    is_server_overloaded,
)
from chatsum.publish_format import (
    TELEGRAPH_ALLOWED_TAGS,
    TOPIC_TIME_RE,
    _LINK_PH_OPEN,
    _LINK_PH_CLOSE,
    MAX_TELEGRAPH_PAYLOAD,
    MAX_TELEGRAPH_RESPLITS,
    HTML_REPORT_TOPICS_HEADER,
    fix_html_nesting,
    sanitize_html_for_telegraph,
    _truncate_html_safe,
    _split_telegram_html,
    _preprocess_for_telegram,
    extract_topic_titles,
    _strip_topic_title,
    extract_toc_entries,
    build_toc_html,
    _protect_links,
    _restore_links,
    _apply_inline_md,
    convert_markdown_to_html,
    build_html_report_body,
    telegraph_payload_size,
    build_part_page_content,
    telegraph_path,
    source_post_allowed,
)
from chatsum.summary_text import (
    build_optimized_json_structure,
    _first_choice_text,
    _empty_response_error,
    is_valid_summary,
    clean_summary_response,
    dedupe_topics_across_chunks,
    build_message_lookup,
    topic_importance_score,
    rank_topic_blocks,
    sort_topics_in_summary_text,
    enrich_summary_with_timestamps,
    extract_summary_time_range,
    calculate_period_info,
)
from chatsum import publish as publish_mod
from chatsum.publish import (
    save_analysis,
    create_telegraph_account,
    edit_telegraph_page,
    TelegraphContentTooBig,
    publish_to_telegraph,
    create_html_report,
    build_summary_stats_message,
)
from chatsum.llm_service import (
    normalize_llm_provider,
    _safe_notify,
    create_google_client,
    create_llm_client,
    provider_display_name,
    provider_reasoning_effort,
    provider_temperature,
    reasoning_display,
    model_display_label,
    get_model_generation_config,
    _provider_runtime_model,
    _persist_llm_provider,
    apply_model_selection,
    load_model_config,
    refresh_model_config,
    save_model_config,
    save_reasoning_effort,
    create_openrouter_client,
    create_nvidia_client,
    create_opencode_client,
    create_tokenharbor_client,
    _rebuild_llm_clients,
    get_current_google_api_key,
    get_current_llm_api_key,
    get_active_llm_client,
    get_active_llm_key_masked,
    _rebuild_provider_client,
    set_llm_api_key_index,
    rotate_llm_api_key,
    get_llm_key_cursor,
    set_llm_key_cursor,
    set_google_api_key_index,
    rotate_google_api_key,
    select_google_api_key_for_new_analysis,
    get_google_key_cursor,
    set_google_key_cursor,
    execute_gemini_request,
    _execute_single_key_request,
    _check_google_key_chars,
    _check_llm_key_chars,
)
from chatsum.summary_core import (
    create_summary,
    estimate_chunk_request_chars,
    estimate_total_ai_processing_seconds,
)
from chatsum.analysis import (
    process_chat_command,
    run_analysis,
    run_analysis_retried,
    scheduled_analysis_job,
)

# Step 4d: the application object and the extracted helpers now live in
# chatsum.*; re-exported here so `import main` keeps working.
from chatsum.app import ChatSumBot, register_handlers
from chatsum.commands import TOPIC_COMMAND_PUBLIC_RE, TOPIC_COMMAND_RE
from chatsum.config_api import (
    _bootstrap_private_file,
    _config_errors_or_exit,
    _is_actions_mode,
    build_session,
    ensure_private_file,
    load_api_keys,
    load_google_api_keys,
    load_prompt_from_file,
    load_users_from_file,
    save_prompt_to_file,
    save_users_to_file,
    update_env_value,
    validate_config,
)
from chatsum.llm_service import (
    model_choice_is_active,
    parse_model_choice,
    parse_model_command,
    parse_reasoning_choice,
)
from chatsum.schedule import (
    load_schedule,
    save_schedule,
    schedule_free_slot,
    schedule_period_from_parsed,
)
from chatsum.topics import reply_topic_id


# VPS-поведение как раньше: валидация на импорте (fail-fast при невалидной
# конфигурации). В Actions (TELEGRAM_SESSION присутствует в окружении)
# валидацию выполняет run_once.py — здесь она пропускается.

if not _is_actions_mode():
    _config_errors_or_exit(_bootstrap_private_file())
else:
    # env из секретов Actions не затирается (override=False).
    load_dotenv('private.txt', override=False)



async def main():
    """Основная функция запуска"""
    bot = ChatSumBot.from_env()
    bot.load_env_config()
    register_handlers(bot)
    print("🚀 Запуск Telegram бота для анализа чатов...")
    print("=" * 60)
    
    await bot.telegram_client.start(phone=bot.PHONE)
    print("✅ Подключение к Telegram установлено")
    
    # Показываем куда будут отправляться результаты
    destination_text = "приватный канал" if bot.RESULTS_DESTINATION != 'me' else "Избранное"
    print(f"\n📮 Результаты будут отправляться в: {destination_text}")
    if bot.RESULTS_DESTINATION != 'me':
        print(f"   ID канала: {bot.RESULTS_DESTINATION}")
        # Проверяем доступность канала
        try:
            channel = await bot.telegram_client.get_entity(bot.RESULTS_DESTINATION)
            channel_name = channel.title if hasattr(channel, 'title') else "Канал"
            print(f"   ✅ Канал найден: {channel_name}")
            
            # Проверяем, является ли канал форумом
            if hasattr(channel, 'forum') and channel.forum:
                print(f"   📁 Форум включен: темы будут создаваться автоматически")
            else:
                print(f"   ℹ️  Форум не включен: все сообщения в общий чат")
                print(f"   💡 Чтобы включить темы, зайдите в настройки канала:")
                print(f"      Управление каналом → Темы → Включить")

            # Право «Удалять сообщения» нужно, чтобы бот убирал команды других
            # администраторов: своё сообщение он удаляет без прав, чужое — нет.
            try:
                perms = await bot.telegram_client.get_permissions(
                    bot.RESULTS_DESTINATION, 'me')
                can_delete = bool(getattr(perms, 'delete_messages', False)
                                  or getattr(perms, 'is_creator', False))
                if can_delete:
                    print("   ✅ Право «Удалять сообщения» есть — команды "
                          "других администраторов будут удаляться")
                else:
                    print("   ⚠️  Нет права «Удалять сообщения»: команды других "
                          "администраторов выполнятся, но останутся в чате.")
                    print("   💡 Включите это право в админке группы результатов.")
            except Exception as e:
                print(f"   ⚠️  Не удалось проверить право на удаление: {e}")
        except Exception as e:
            print(f"   ⚠️  Не могу получить доступ к каналу: {e}")
            print(f"   💡 Убедитесь что вы являетесь владельцем/админом канала")
            print(f"   💡 Или закомментируйте TELEGRAM_GROUP_ID в private.txt")
    
    # Показываем текущую LLM-конфигурацию (ключи — private.txt, параметры — MODEL_CONFIG.txt)
    print(f"\n🤖 Конфигурация LLM (провайдер {bot.LLM_PROVIDER}, {bot.provider_display_name()}):")
    print(f"   • CURRENT_MODEL={bot.CURRENT_MODEL or 'не задан'}")
    print(f"   • GEMINI_MODEL={bot.GEMINI_DEFAULT_MODEL or 'не задана'} / OPENROUTER_MODEL={bot.OPENROUTER_DEFAULT_MODEL or 'не задана'} / NVIDIA_MODEL={bot.NVIDIA_DEFAULT_MODEL or 'не задана'} / OPENCODE_MODEL={bot.OPENCODE_DEFAULT_MODEL or 'не задана'} / TOKENHARBOR_MODEL={bot.TOKENHARBOR_DEFAULT_MODEL or 'не задана'}")
    _eff = {'google': bot.GEMINI_REASONING_EFFORT, 'openrouter': bot.OPENROUTER_REASONING_EFFORT,
            'nvidia': bot.NVIDIA_REASONING_EFFORT, 'opencode': bot.OPENCODE_REASONING_EFFORT,
            'tokenharbor': bot.TOKENHARBOR_REASONING_EFFORT}[bot.LLM_PROVIDER]
    _chk = {'google': bot.GEMINI_CHUNK_MAX_CHARS, 'openrouter': bot.OPENROUTER_CHUNK_MAX_CHARS,
            'nvidia': bot.NVIDIA_CHUNK_MAX_CHARS, 'opencode': bot.OPENCODE_CHUNK_MAX_CHARS,
            'tokenharbor': bot.TOKENHARBOR_CHUNK_MAX_CHARS}[bot.LLM_PROVIDER]
    print(f"   • REASONING_EFFORT={_eff or 'не задан'} / CHUNK_MAX_CHARS={_chk or 'не задан'} / TEMPERATURE={bot.provider_temperature()}")
    print(f"   • Ключи: Google {len(bot.GOOGLE_API_KEYS)}, OpenRouter {len(bot.LLM_API_KEYS.get('openrouter') or [])}, NVIDIA {len(bot.LLM_API_KEYS.get('nvidia') or [])}, OpenCode Go {len(bot.LLM_API_KEYS.get('opencode') or [])}, TokenHarbor {len(bot.LLM_API_KEYS.get('tokenharbor') or [])}")
    print(f"   • Экспорт результатов: {'HTML файлы 📄' if bot.USE_HTML_EXPORT else 'Telegraph 🌐'}")
    
    # Показываем настройки фильтрации
    print(f"\n🎯 Настройки оптимизации:")
    print(f"   • Исключенные пользователи: {', '.join(bot.EXCLUDED_USERS) if bot.EXCLUDED_USERS else 'Нет'}")
    print(f"   • Приоритетные пользователи: {', '.join(bot.PRIORITY_USERS) if bot.PRIORITY_USERS else 'Нет'}")
    print(f"   • Минимальная длина сообщения: {MIN_MESSAGE_LENGTH} символов")
    
    print("\n💡 Отправьте команду /sum в любом чате для анализа с AI")
    print("💡 Используйте /copy для экспорта без затрат на API")
    print("=" * 60)
    print("\n👀 Ожидание команд...")
    print("💡 Нажмите Ctrl+C для остановки бота")
    
    try:
        # Запуск планировщика
        bot.reload_schedule()
        bot.scheduler.start()
        await bot.telegram_client.run_until_disconnected()
    except KeyboardInterrupt:
        print("\n🔄 Завершение работы...")
    finally:
        # Остановка планировщика
        try:
            if bot.scheduler.running:
                bot.scheduler.shutdown(wait=False)
                print("✅ Планировщик остановлен")
        except Exception as e:
            print(f"⚠️ Ошибка при остановке планировщика: {e}")
        
        # Graceful shutdown: закрываем HTTP клиент и Telegram соединение
        try:
            await bot.http_client.aclose()
            print("✅ HTTP клиент закрыт")
        except Exception as e:
            print(f"⚠️ Ошибка при закрытии HTTP клиента: {e}")
        
        try:
            await bot.telegram_client.disconnect()
            print("✅ Соединение с Telegram закрыто")
        except Exception as e:
            print(f"⚠️ Ошибка при закрытии соединения Telegram: {e}")



if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n")
        print("=" * 60)
        print("🛑 Бот остановлен пользователем (Ctrl+C)")
        print("=" * 60)
        print("\n💡 Для запуска снова используйте: python3 main.py")
        print("✅ Все сессии сохранены\n")
