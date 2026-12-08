"""Configuration bootstrap and text-file IO (step 4d).

VPS import-time bootstrap of `private.txt`, validation, provider key loading,
Telethon session building and the user/prompt file loaders. Nothing here
imports main.py: shared helpers come from chatsum.telegram_bootstrap.
"""
import os
import re
import shutil

from dotenv import load_dotenv

from chatsum import telegram_bootstrap


def ensure_private_file():
    """
    Создает файл private.txt из шаблона private.txt.example, если он не существует.
    Возвращает True, если файл был только что создан (нужна настройка).
    """
    private_file = 'private.txt'
    template_file = 'private.txt.example'
    
    if os.path.exists(private_file):
        return False  # Файл уже существует
    
    if not os.path.exists(template_file):
        print(f"⚠️  Файл {template_file} не найден!")
        print(f"   Создайте файл {private_file} вручную с вашими API ключами.")
        return False
    
    try:
        # Копируем шаблон в private.txt
        shutil.copy2(template_file, private_file)
        print(f"✅ Создан файл {private_file} из шаблона {template_file}")
        print(f"⚠️  ВАЖНО: Отредактируйте {private_file} и укажите ваши реальные API ключи!")
        print(f"   После этого перезапустите бота.")
        return True  # Файл был создан из шаблона
    except Exception as e:
        print(f"❌ Ошибка при создании {private_file}: {e}")
        print(f"   Создайте файл {private_file} вручную, скопировав {template_file}")
        return False


def validate_config():
    """
    Проверяет, что конфигурация заполнена реальными значениями, а не заглушками.
    """
    api_id = os.getenv('TELEGRAM_API_ID', '')
    api_hash = os.getenv('TELEGRAM_API_HASH', '')
    phone = os.getenv('TELEGRAM_PHONE', '')
    llm_model = (
        os.getenv('GEMINI_MODEL', '').strip()
        or os.getenv('OPENROUTER_MODEL', '').strip()
        or os.getenv('NVIDIA_MODEL', '').strip()
        or os.getenv('OPENCODE_MODEL', '').strip()
        or os.getenv('TOKENHARBOR_MODEL', '').strip()
        or os.getenv('MODEL', '').strip()
    )
    if not llm_model:
        # Model now lives in MODEL_CONFIG.txt (one push updates all modes);
        # env/private.txt is fallback only. Accept file value here so moving
        # *_MODEL out of private.txt does not fail validation.
        # private.txt holds only keys; MODEL/TEMPERATURE/REASONING_EFFORT/
        # CHUNK_MAX_CHARS live per-provider in MODEL_CONFIG.txt
        # (GEMINI_* / OPENROUTER_* / NVIDIA_* / OPENCODE_* / TOKENHARBOR_*).
        try:
            # MODEL_CONFIG.txt lives next to main.py at the repo root; this
            # module sits in chatsum/, so the root is the parent directory.
            cfg_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                'MODEL_CONFIG.txt')
            with open(cfg_path, 'r', encoding='utf-8') as fh:
                for raw in fh.read().splitlines():
                    s = raw.strip()
                    if not s or s.startswith('#') or '=' not in s:
                        continue
                    k, v = s.split('=', 1)
                    if k.strip().upper() in ('MODEL', 'GEMINI_MODEL',
                                             'OPENROUTER_MODEL', 'NVIDIA_MODEL',
                                             'OPENCODE_MODEL', 'TOKENHARBOR_MODEL'):
                        v = v.split('#', 1)[0].strip()
                        if v:
                            llm_model = v
                            break
        except OSError:
            pass
    
    # Список заглушек, которые могут быть в шаблоне
    placeholders = [
        'ваш_api_id', 'ваш_api_hash', 'ваш_google_ключ', 'ваша_gemini_модель',
        'your_api_id', 'your_api_hash', 'your_google_key', 'your_gemini_model',
        'ваш_telegram_api_id', 'ваш_telegram_api_hash'
    ]
    
    errors = []
    
    # Проверка TELEGRAM_API_ID
    if not api_id or api_id in placeholders:
        errors.append("TELEGRAM_API_ID не заполнен или содержит заглушку")
    else:
        try:
            int(api_id)  # Проверяем, что это число
        except ValueError:
            errors.append(f"TELEGRAM_API_ID должен быть числом, получено: {api_id}")
    
    # Проверка TELEGRAM_API_HASH
    if not api_hash or api_hash in placeholders:
        errors.append("TELEGRAM_API_HASH не заполнен или содержит заглушку")
    
    # Проверка TELEGRAM_PHONE
    if not phone or phone in placeholders:
        errors.append("TELEGRAM_PHONE не заполнен или содержит заглушку")
    elif not phone.startswith('+'):
        errors.append("TELEGRAM_PHONE должен начинаться с '+' (например, +79001234567)")
    
    # Проверка LLM-ключей: годится любой провайдер. Ключей может быть
    # несколько на провайдера (ротация по 429) — берём весь список
    # (BASE, BASE<N>, BASE+S), как это делает бот на старте.
    # private.txt хранит только ключи; параметры модели — в MODEL_CONFIG.txt.
    valid_keys = [k for base in ('GOOGLE_API_KEY', 'OPENROUTER_API_KEY',
                                 'NVIDIA_API_KEY', 'OPENCODE_GO_API_KEY',
                                 'TOKENHARBOR_API_KEY')
                  for k in load_api_keys(base) if k and k not in placeholders]
    if not valid_keys:
        errors.append("Не найден ни один валидный ключ: GOOGLE_API_KEY(N/KEYS) / OPENROUTER_API_KEY / NVIDIA_API_KEY / OPENCODE_GO_API_KEY / TOKENHARBOR_API_KEY")
    
    # Проверка модели (любой провайдер)
    if not llm_model or llm_model in placeholders:
        errors.append("Модель не задана: нужен GEMINI_MODEL / OPENROUTER_MODEL / NVIDIA_MODEL / OPENCODE_MODEL / TOKENHARBOR_MODEL (в MODEL_CONFIG.txt)")
    
    return errors


def load_api_keys(base_name):
    """Список ключей провайдера из private.txt / environment.

    Общий загрузчик для OpenAI-совместимых шлюзов (openrouter, nvidia,
    opencode, tokenharbor) — аналог списка Google. Поддерживает
    BASE, BASE1, BASE2, ... (любое количество) и сводный BASE+S (ключи
    через запятую, точку с запятой, пробелы или переносы строк — без
    потолка). Порядок: primary → indexed (численно) → bundle, дубликаты
    режутся с сохранением порядка.

    Нужен для ротации по 429: у бесплатных ключей Token Harbor свой
    недельный запас, и переход на следующий ключ продлевает работу.
    Чистая логика, исключений не бросает.
    """
    keys = []

    primary_key = os.getenv(base_name, '').strip()
    if primary_key:
        keys.append(primary_key)

    indexed_keys = []
    pattern = re.compile(re.escape(base_name) + r'(\d+)$')
    for env_key, env_value in os.environ.items():
        m = pattern.fullmatch(env_key)
        if m:
            value = env_value.strip()
            if value:
                indexed_keys.append((int(m.group(1)), value))

    indexed_keys.sort(key=lambda item: item[0])
    keys.extend([value for _, value in indexed_keys])

    bundle = os.getenv(base_name + 'S', '')
    if bundle:
        keys.extend([k for k in re.split(r'[\s,;]+', bundle) if k.strip()])

    # Убираем дубликаты с сохранением порядка
    unique_keys = []
    seen = set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique_keys.append(key)

    return unique_keys


def load_google_api_keys():
    """Список Google API ключей (GOOGLE_API_KEY, GOOGLE_API_KEY1..N,
    сводный GOOGLE_API_KEYS) — через общий load_api_keys."""
    return load_api_keys('GOOGLE_API_KEY')


def _is_actions_mode():
    """True, если сессия приходит из окружения (GitHub Actions).

    Важно отличать «TELEGRAM_SESSION не задан» (VPS → файловая сессия) от
    «задан пустым» (незаполненный секрет Actions → ошибка конфигурации,
    которую ловит preflight в run_once.py). os.getenv() для этого не годится:
    пустой секрет раскрывается в '', и он тоже falsy. Поэтому проверяем
    наличие переменной в окружении.
    """
    return 'TELEGRAM_SESSION' in os.environ


def _config_errors_or_exit(file_just_created=False):
    """При невалидной конфигурации печатает инструкцию и завершает процесс.

    Общий код для импорт-тайм проверки (VPS) и load_env_config().
    """
    config_errors = validate_config()
    if not config_errors:
        return
    if file_just_created:
        print("\n" + "="*60)
        print("📋 Файл private.txt создан из шаблона")
        print("="*60)
    else:
        print("\n❌ Ошибки конфигурации в private.txt:")

    for error in config_errors:
        print(f"   • {error}")

    print("\n📝 Инструкция:")
    print("   1. Откройте файл private.txt")
    print("   2. Замените все значения-заглушки на ваши реальные API ключи")
    print("   3. Перезапустите бота")
    print("\n💡 Где получить ключи:")
    print("   • Telegram API: https://my.telegram.org/auth")
    print("   • Google AI Studio: https://aistudio.google.com")
    raise SystemExit(1)


def _bootstrap_private_file():
    """VPS import-time bootstrap: ensure private.txt, load env, return created."""
    created = ensure_private_file()
    load_dotenv('private.txt', override=False)
    return created


def build_session():
    """Возвращает сессию Telethon: StringSession (Actions) или файловую (VPS).

    Маршрут определяется наличием TELEGRAM_SESSION в окружении, а не его
    непустотой: незаполненный секрет Actions не должен молча уводить на
    файловую сессию (это ловит preflight в run_once.py как ошибку).
    """
    return telegram_bootstrap.build_session(_is_actions_mode())


def load_users_from_file(filename):
    """
    Загружает список пользователей из файла
    Args:
        filename: Путь к файлу со списком пользователей
    Returns:
        Список имен пользователей
    """
    if not os.path.exists(filename):
        print(f"⚠️ Файл {filename} не найден, используется пустой список")
        return []
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Удаляем комментарии (строки начинающиеся с #)
        lines = [line.strip() for line in content.split('\n')
                 if line.strip() and not line.strip().startswith('#')]
        
        # Обрабатываем каждую строку
        users = []
        for line in lines:
            # ИСПРАВЛЕНИЕ: Разделяем только по запятой и точке с запятой
            # НЕ разделяем по пробелам, чтобы сохранить составные имена
            if ',' in line or ';' in line:
                parts = re.split(r'[,;]+', line)
                users.extend([p.strip() for p in parts if p.strip()])
            else:
                # Если нет разделителей - вся строка это одно имя
                users.append(line.strip())
        
        return users
        
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return []


def load_prompt_from_file(filename):
    """
    Загружает промпт из файла
    
    Args:
        filename: Путь к файлу с промптом
    
    Returns:
        Текст промпта или дефолтный промпт при ошибке
    """
    if not os.path.exists(filename):
        print(f"⚠️  Файл {filename} не найден, используется дефолтный промпт")
        return "Проанализируй сообщения и создай структурированную выжимку."
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return "Проанализируй сообщения и создай структурированную выжимку."


def save_users_to_file(filename, users):
    """
    Сохраняет список пользователей в файл
    
    Args:
        filename: Путь к файлу
        users: Список пользователей
    """
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write("# Автоматически обновлено ботом\n")
            f.write("# Можно редактировать вручную\n\n")
            for user in users:
                f.write(f"{user}\n")
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def save_prompt_to_file(filename, prompt):
    """
    Сохраняет промпт в файл
    
    Args:
        filename: Путь к файлу
        prompt: Текст промпта
    """
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(prompt)
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def update_env_value(filename, key, value):
    """
    Обновляет или добавляет переменную окружения в файле .env (private.txt)
    
    Args:
        filename: Путь к файлу
        key: Имя переменной
        value: Значение переменной
    """
    if not os.path.exists(filename):
        print(f"⚠️  Файл {filename} не найден")
        return False
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
        
        updated = False
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('#') or '=' not in stripped:
                new_lines.append(line)
                continue
            
            current_key = stripped.split('=', 1)[0].strip()
            if current_key == key:
                new_lines.append(f"{key}={value}")
                updated = True
            else:
                new_lines.append(line)
        
        if not updated:
            if new_lines and new_lines[-1] != '':
                new_lines.append('')
            new_lines.append(f"{key}={value}")
        
        with open(filename, 'w', encoding='utf-8') as f:
            f.write('\n'.join(new_lines) + '\n')
        
        return True
    except Exception as e:
        print(f"❌ Ошибка при обновлении {filename}: {e}")
        return False

