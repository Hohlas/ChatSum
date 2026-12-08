"""Immutable constants and lookup tables shared across ChatSum modules.

Pure data only: no main.py imports, no runtime state.
"""
import re
from datetime import timedelta, timezone


# Скомпилированные регулярные выражения для конвертации Markdown в HTML
MD_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')


MD_ITALIC_RE = re.compile(r'\*(.+?)\*')


MD_LINK_RE = re.compile(r'\[([^\]]+)\]\(([^\)]+)\)')


# Московское время (UTC+3) — для отображения и планировщика
MSK = timezone(timedelta(hours=3))


# Базовые имена env-переменных OpenAI-совместимых провайдеров.
# Google грузится тем же загрузчиком с базой GOOGLE_API_KEY (см. ниже).
LLM_KEY_ENV_BASE = {
    'openrouter': 'OPENROUTER_API_KEY',
    'nvidia': 'NVIDIA_API_KEY',
    'opencode': 'OPENCODE_GO_API_KEY',
    'tokenharbor': 'TOKENHARBOR_API_KEY',
}


ALLOWED_LLM_PROVIDERS = ('google', 'openrouter', 'nvidia', 'opencode', 'tokenharbor')


PROVIDER_BASE_URL = {
    'google': 'https://generativelanguage.googleapis.com/v1beta/openai/',
    'openrouter': 'https://openrouter.ai/api/v1',
    'nvidia': 'https://integrate.api.nvidia.com/v1',
    'opencode': 'https://opencode.ai/inference/go/openai/v1',
    'tokenharbor': 'https://tokenharbor.ai/v1',
}


PROVIDER_DISPLAY = {
    'google': 'Google Gemini',
    'openrouter': 'OpenRouter',
    'nvidia': 'NVIDIA',
    'opencode': 'OpenCode Go',
    'tokenharbor': 'Token Harbor',
}


ALLOWED_REASONING_EFFORTS = {'none', 'low', 'medium', 'high'}


# Выбор модели для команды /model: (провайдер, модель, подпись). Порядок —
# это порядок цифр в сообщении. Верхние три — рабочий набор владельца: Qwen
# через подписку OpenRouter, DeepSeek через подписку OpenCode Go, Gemini.
# Четвёртая — GLM-5.3-Flash на той же подписке OpenCode Go (тот же ключ и
# тот же шлюз, меняется только имя модели). Пятая — DeepSeek V4.1 Flash Free
# через шлюз Token Harbor. Остальные модели провайдеров
# остаются доступны через /set_model.
MODEL_CHOICES = (
    ('openrouter', 'qwen/qwen3.8-flash', 'Qwen 3.8 Flash'),
    ('opencode', 'deepseek-v4.1-flash', 'DeepSeek V4.1 Flash'),
    ('google', 'gemini-3.8-flash', 'Gemini 3.8 Flash'),
    ('opencode', 'glm-5.3-flash', 'GLM-5.3-Flash'),
    ('tokenharbor', 'deepseek-v4.1-flash:free', 'DeepSeek V4.1 Flash Free'),
)


# Сколько ждём номер после списка /model. Ожидание живёт в памяти процесса:
# перезапуск его сбрасывает, ничего страшного.
MODEL_CHOICE_TTL_SEC = 300


# Уровни reasoning в порядке номеров меню. Кортеж, а не set: порядок цифр
# должен быть стабильным между сообщениями и запусками.
REASONING_CHOICES = ('none', 'low', 'medium', 'high')


REASONING_LABELS = {
    'none': 'без рассуждений',
    'low': 'низкий',
    'medium': 'средний',
    'high': 'высокий',
}


# Команда выбора модели: '/model', псевдоним '/models' и их голые формы в теме
# результатов. Необязательное число после слова — номер из списка.
MODEL_COMMAND_RE = re.compile(r'^/?(?:model|models)(?:\s+(\d+))?\s*$', re.IGNORECASE)


# --- MODEL_CONFIG.txt: где что лежит -------------------------------------
# Строка модели активного провайдера живёт в файле дважды: в блоке своего
# провайдера (какая модель у него вообще) и в хвостовом разделе «АКТИВНАЯ
# МОДЕЛЬ» (что выбрано сейчас; читается последней, поэтому она и решает).
# Обе копии пишет один код ниже и держит их одинаковыми. Блоки ищутся по
# заголовкам, а не по номерам строк: номера меняются от любой правки руками.
PROVIDER_BLOCK_HEADERS = {
    'google': '═══ GOOGLE',
    'openrouter': '═══ OPENROUTER',
    'opencode': '═══ OPENCODE',
    'nvidia': '═══ NVIDIA',
    'tokenharbor': '═══ TOKENHARBOR',
}


ACTIVE_SECTION_HEADER = '═══ АКТИВНАЯ МОДЕЛЬ'


ACTIVE_SECTION_TITLE = '# ═══ АКТИВНАЯ МОДЕЛЬ (строки пишет бот командой /model) ═══'


MODEL_KEYS = {'google': 'GEMINI_MODEL', 'openrouter': 'OPENROUTER_MODEL',
              'nvidia': 'NVIDIA_MODEL', 'opencode': 'OPENCODE_MODEL',
              'tokenharbor': 'TOKENHARBOR_MODEL'}


# Конфигурация фильтрации сообщений
MIN_MESSAGE_LENGTH = 3  # Минимальная длина сообщения (символов)


NOISE_PATTERNS = [
    r'^[\+\-\*]+$',  # +, -, *, ++, --
    r'^(ок|ok|лол|lol|хаха|haha|да|yes|нет|no)$',  # Односложные ответы
    r'^[\.\!\?]+$',  # Только знаки препинания
    r'^[👍👎👌✅❌🔥💪🎉😂😅]+$',  # Только эмодзи
]


# Базовая конфигурация разбиения на чанки (по символам)
# Используется как fallback для моделей без специальных настроек.
DEFAULT_CHUNK_MAX_CHARS = 60000


# Перехлёст задаётся в абсолютных символах, а не долей от лимита: объём
# контекста, нужный чтобы не разорвать связный разговор на границе, не
# зависит от размера чанка. ~3000 символов ≈ десятки коротких сообщений.
DEFAULT_CHUNK_OVERLAP_CHARS = 3000


# Потолок: перехлёст не должен занимать больше четверти чанка, иначе
# на маленьких лимитах он съедает полезный объём.
DEFAULT_CHUNK_OVERLAP_MAX_RATIO = 0.25


# Порог ровности двух последних чанков: если меньший делит их общий размер
# хуже чем 60/40, хвост пересобирается примерно пополам. Грубее некуда:
# точный порог вроде 55/45 чаще упирался бы в охранное условие (половины
# с перехлёстом не влезают в лимит) и оставлял исходное деление.
REBALANCE_MIN_SHARE = 0.40


# Кэш досчёта частичных сводок: удачные чанки прошлой попытки переиспользуются,
# повторная попытка досчитывает только битые (не платим заново за готовое,
# меньше шансов снова упереться в шторм 503). Ключ — resume_key вызывателя
# ('inbox:<msg_id>' / 'due:<task_key>:<date_key>'), внутри — по отпечатку чанка
# (кортеж message_id). Повтор обрабатывает ТЕ ЖЕ собранные сообщения (тот же
# JSON, без повторной загрузки из Telegram): messages_data лежат в той же
# записи. Только память процесса: промах (рестарт, смена лидера) — обычное
# выполнение с нуля, правильность от кэша не зависит. Живёт запись только пока
# идёт борьба: успех/финал/тотальный провал удаляют её явно (см. run_analysis
# и run_once), TTL и потолок — лишь страховка от бесхозных остатков
# (например, слот в долгой тишине скипа). Числа ниже — предложение, владелец
# правит осознанно.
RESUME_CACHE_TTL_SEC = 3 * 3600  # страховка для долгих штормов в тишине скипов


RESUME_CACHE_MAX_ENTRIES = 10    # потолок записей (сообщения + тексты чанков)


# Повторы анализа в режимах без внешнего цикла (VPS-команда, VPS-планировщик,
# ручной --due): столько же попыток и та же пауза, что у inbox-дежурства.
# Числа — предложение, владелец правит осознанно.
RETRY_MAX_ATTEMPTS = 5


RETRY_PAUSE_SEC = 30
