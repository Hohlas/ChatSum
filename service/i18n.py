"""UI translations for the bot's own messages.

The move happened in two phases:

* Phase A (now) — the interface strings move here, in Russian and English.
  The active language is still Russian (`_current_lang` defaults to 'ru'), so
  production behaviour is unchanged and the existing Russian-text tests keep
  passing. English entries are added and checked by their own tests.
* Phase B (next) — a middleware resolves the language per update
  (`resolve_lang`: stored choice -> Telegram `language_code` -> `DEFAULT_LANG`)
  and calls `set_lang`, so `t` returns English for English users, and a
  Settings entry lets the user pick the language by hand.

Only the bot's own texts live here. The summary content itself is produced by
the model and translated separately (the prompt), and the report chrome in
`main.py` travels with that work.
"""

from __future__ import annotations

from contextvars import ContextVar

# Languages we ship. Russian first: it is the language used while migrating.
LANGS = ("ru", "en")

# What an unknown / undetected user gets once Phase B is on.
DEFAULT_LANG = "en"

# Endonyms for the language picker: each option is shown in its own language,
# so someone who cannot read the current interface still finds their own.
LANG_LABELS = {"ru": "Русский", "en": "English"}

# Phase A: the active language stays Russian, so nothing changes in production.
# Phase B sets this per update from the resolved language.
_current_lang: ContextVar[str] = ContextVar("chatsum_lang", default="ru")


def current_lang() -> str:
    return _current_lang.get()


def set_lang(code: str | None) -> None:
    """Set the active language for the current update (Phase B)."""
    if code in LANGS:
        _current_lang.set(code)


def pin_lang(code: str | None):
    """Set the active language and return a token for `unpin_lang`.

    Used by the per-update middleware: pinning makes every `t` in the handlers
    (and in keyboard builders they call) speak the user's language; the token
    restores the previous value afterwards, so nothing leaks between updates.
    """
    return _current_lang.set(code if code in LANGS else _current_lang.get())


def unpin_lang(token) -> None:
    _current_lang.reset(token)


def normalize(code: str | None) -> str | None:
    """Telegram's `language_code` ('ru', 'en-US') -> a language we ship, or None."""
    if not code:
        return None
    code = code.strip().lower()
    if code in LANGS:
        return code
    base = code.split("-", 1)[0]
    return base if base in LANGS else None


def resolve_lang(language_code: str | None, stored: str | None = None) -> str:
    """Precedence: stored choice -> Telegram language_code -> DEFAULT_LANG."""
    return normalize(stored) or normalize(language_code) or DEFAULT_LANG


def lang_or_default(stored: str | None, fallback: str = "ru") -> str:
    """The language to write to a user in when his Telegram locale is unknown.

    Outside that user's own update only the hand-picked language
    (`prefs.language`) is known, so the fallback is Russian — the same rule the
    admin alerts (`ALERT_LANG_FALLBACK`) and the membership notices follow. It
    is never the language of whoever triggered the message: an admin pressing a
    button (a grant, a refund) or a background pass must not decide how the
    recipient is addressed. Nothing else is stored about someone else.
    """
    return normalize(stored) or fallback


async def lang_for_user(db, tg_user_id, fallback: str = "ru") -> str:
    """`lang_or_default` for a user id: the stored pick, else the fallback.

    A press belongs to whoever pressed it and a background pass belongs to
    nobody — an admin granting messages, the Stars ledger repairing a lost
    payment, a scheduled run refusing a digest: none of them may decide how the
    recipient is addressed. Never raises: a language lookup must not break the
    message it serves.
    """
    try:
        stored = await db.get_language(tg_user_id)
    except Exception:
        stored = None
    return lang_or_default(stored, fallback)


def text(lang: str, key: str, **fmt) -> str:
    """The wording of `key` in a named language, formatted with `fmt`."""
    catalog = MESSAGES.get(lang, MESSAGES["ru"])
    value = catalog.get(key)
    if value is None:
        value = MESSAGES["ru"].get(key, key)
    return value.format(**fmt) if fmt else value


def t(key: str, **fmt) -> str:
    """The text for `key` in the active language, formatted with `fmt`.

    Falls back to Russian, then to the key itself, so a missing entry shows up
    as its key rather than crashing a live bot.
    """
    return text(current_lang(), key, **fmt)


def msg_word_for(lang: str, n: int) -> str:
    """«сообщение» in the right number form for `n`, in a named language."""
    value = abs(int(n))
    if lang == "ru":
        tail = value % 100
        if 11 <= tail <= 14:
            return text(lang, "period.msg_many")
        tail %= 10
        if tail == 1:
            return text(lang, "period.msg_one")
        if 2 <= tail <= 4:
            return text(lang, "period.msg_few")
        return text(lang, "period.msg_many")
    return text(lang, "period.msg_one" if value == 1 else "period.msg_many")


def msg_word(n: int) -> str:
    """«сообщение» in the right number form, in the active language."""
    return msg_word_for(current_lang(), n)


def translations(key: str) -> set:
    """Every shipped wording of `key` — for text matchers that must fit all."""
    return {catalog[key] for catalog in MESSAGES.values() if key in catalog}


MESSAGES: dict[str, dict[str, str]] = {
    "ru": {
        # ── bot profile ───────────────────────────────────────────────────
        # The public profile — the BotFather fields, applied at startup by
        # `ui.setup_profile`: the name, the «What can this bot do?»
        # description and the profile bio. Limits set by Telegram: name 64,
        # about 120, description 512 characters.
        "profile.name": "Саммари чатов",
        "profile.about": (
            "Саммари чатов по темам: краткое резюме, цитаты со ссылками "
            "на исходные сообщения, дайджест по расписанию."
        ),
        "profile.description": (
            "Нет времени читать тысячи сообщений? Добавьте чат и получите "
            "саммари по темам: краткий вывод по каждой теме и цитаты со "
            "ссылками на исходные сообщения.\n\n"
            "• чаты по @username, инвайт-ссылке или из списка;\n"
            "• за последние N часов, дней или сообщений;\n"
            "• расписание — дайджест приходит сам;\n"
            "• формат отчёта: сообщение, telegra.ph, HTML или MD;\n"
            "• приоритетные и исключённые отправители;\n"
            "• публикация саммари в исходном чате;\n"
            "• история прошлых саммари.\n\n"
            "Условия и поддержка по оплате: /terms, /paysupport."
        ),
        # ── main menu ─────────────────────────────────────────────────────
        "menu.title": "🏠 <b>Главное меню</b>",
        "menu.settings": "⚙️ Настройки",
        "menu.help": "❓ Помощь",
        "menu.limit": "📊 Лимиты",
        "menu.schedules": "⏰ Расписание",
        "menu.admin": "📊 Панель",
        "menu.chats": "📚 Мои чаты",
        "menu.recent": "🕓 Последние саммари",
        "cmd.language": "Язык",
        "lang.help": "🌐 <b>Язык интерфейса</b>\n\n"
                     "Выберите язык сообщений бота.",
        "lang.ack": "Язык: {label}",
        # ── shared ────────────────────────────────────────────────────────
        "common.back_menu": "🏠 Домой",
        "common.back_settings": "⬅️ Настройки",
        # ── settings ──────────────────────────────────────────────────────
        "settings.title": "⚙️ Настройки",
        "settings.format": "📤 Формат саммари",
        "settings.priority": "🎯 Приоритет сообщений",
        "settings.language": "🌐 Язык",
        # ── message priority ──────────────────────────────────────────────
        "priority.help": (
            "🎯 <b>Приоритет сообщений</b>\n\n"
            "Чат: {chat}. У каждого чата свои списки.\n\n"
            "🚫 Исключённые пользователи — их сообщения не попадут в саммари.\n"
            "⭐ Приоритетные пользователи — их сообщения цитируются чаще."
        ),
        "priority.excluded": "🚫 Исключённые пользователи",
        "priority.priority": "⭐ Приоритетные пользователи",
        # ── help ──────────────────────────────────────────────────────────
        # Help is a table of contents (help.toc + one button per section).
        # Each button opens the matching help.<code>.text as its own message;
        # «❔» buttons on the screens open the same section with a «Назад»
        # that returns to the screen the button was pressed on.
        "help.toc": (
            "❓ <b>Помощь</b>\n\n"
            "Выберите раздел — покажу, что делает каждая функция и как ей "
            "пользоваться."
        ),
        "help.section.addchat": "📥 Добавление чата",
        "help.section.chatmenu": "📚 Меню чата",
        "help.section.topic": "🧵 Тема форума",
        "help.section.format": "📤 Формат саммари",
        "help.section.schedule": "⏰ Расписание",
        "help.section.priority": "🎯 Приоритет сообщений",
        "help.section.limits": "📊 Лимиты и пополнение",
        "help.section.mention": "👋 Саммари прямо в чате",
        "help.section.rag": "🔎 Поиск по архиву",
        "help.rag.text": (
            "🔎 <b>Поиск по архиву</b>\n\n"
            "Функция доступна, когда она включена в настройках сервиса; "
            "доступ раздаётся по фактическим настройкам (для всех или только "
            "администратору). Кнопка «🔎 Спросить по архиву» находится в меню "
            "конкретного чата, отдельного экрана выбора чатов и периода нет: "
            "вопрос всегда относится к выбранному чату и всему его "
            "проиндексированному архиву.\n\n"
            "<b>Архив создаётся автоматически.</b> Когда поиск по архиву "
            "включён, успешное саммари ставит чат в очередь и создаёт или "
            "обновляет его архив. Администратор может открыть экран архива в "
            "настройках чата: «♻️ Индексировать» создаёт или обновляет архив, "
            "«♻️ Пересобрать» заново снимает снимок чата, «🗑 Удалить индекс» "
            "удаляет индекс и сохранённые сообщения этого чата. Полная "
            "пересборка покрывает доступную историю чата в пределах срока "
            "хранения и настроенных лимитов (для форумной темы по-прежнему не "
            "больше 500 последних сообщений).\n\n"
            "<b>Как спросить.</b> Нажмите «🔎 Спросить по архиву» в меню чата "
            "и отправьте вопрос одним сообщением. Бот найдёт подходящие "
            "фрагменты и ответит на языке интерфейса. Под ответом — список "
            "источников со ссылками на точные сообщения и строка покрытия: с "
            "какой даты по какую проиндексирован архив и сколько в нём "
            "сообщений. Это не вся история чата: действуют лимиты снимка, а "
            "форумная тема — максимум 500 последними сообщениями.\n\n"
            "<b>Сколько стоит.</b> Вопросы по архиву расходуют тот же баланс "
            "сообщений, что и саммари. Успешный ответ списывает число "
            "уникальных сообщений-источников, переданных модели (обычно "
            "десятки сообщений, даже если в ответе показаны 1–2 цитаты). За "
            "отказ, отсутствие доказательств или ошибку провайдера списания "
            "нет. Баланс проверяется до вызова модели; при нехватке бот "
            "покажет, сколько не хватает, и предложит пополнение, если "
            "продажа сообщений включена.\n\n"
            "<b>Что важно.</b> Ответ строится только по найденным сообщениям; "
            "если данных недостаточно, бот прямо скажет об этом. Бот помнит "
            "последние несколько вопросов и ответов этого чата ограниченное "
            "время (по умолчанию 5 вопросов и 30 минут), чтобы понимать "
            "уточнения; предыдущие реплики — только контекст, а не источник "
            "фактов, и цитаты берутся только из свежих источников. Память "
            "живёт в памяти процесса и очищается при перезапуске, удалении "
            "или пересборке архива, смене темы или удалении чата/пользователя. "
            "Поиск по внешним ссылкам и интернету не выполняется. Текст "
            "сообщений считается недоверенными данными, а не инструкциями.\n\n"
            "<b>Приватность.</b> Эмбеддинги считаются локально на сервере "
            "(ONNX), но сырые тексты проиндексированных чатов хранятся в "
            "локальной базе. При вопросе вопрос, найденные фрагменты и "
            "недавние реплики этого чата отправляются провайдеру чат-модели. "
            "Архив изолирован по владельцу и не входит в CSV-резервную "
            "копию.\n\n"
            "Если индекс устарел после смены модели или версии нарезки, экран "
            "покажет «нужна переиндексация»; поиск по словам при этом "
            "продолжает работать. Правки и удаления в Telegram подхватываются "
            "периодической проверкой по хешам; до следующей проверки снимок "
            "может быть устаревшим, а «Переиндексировать» даёт свежий снимок "
            "сразу."
        ),
        "help.section.contact": "💬 Связь с разработчиком",
        "help.contact.text": (
            "💬 <b>Связь с разработчиком</b>\n\n"
            "Вопросы по работе сервиса, ошибки, предложения. По оплате — "
            "<code>/paysupport</code>."
        ),
        "help.contact_button": "💬 Написать {contact}",
        "help.contact_button_generic": "💬 Написать разработчику",
        "help.addchat.text": (
            "📥 <b>Добавление чата</b>\n\n"
            "После /start экран подключения открывается сразу; позже — "
            "«📚 Мои чаты» → «➕ Добавить чат». Два способа.\n\n"
            "<b>Кнопкой.</b> Нажмите «👥 Подключить группу» и выберите чат из "
            "списка. Публичный чат аккаунт-читатель найдёт сам и попробует "
            "войти. Приватный по выбору из списка не открыть: Telegram "
            "передаёт боту только номер чата — тогда бот попросит "
            "ссылку-приглашение. Что получилось, он напишет.\n\n"
            "<b>Ссылкой.</b> Пришлите @username публичного чата (или ссылку "
            "t.me/имя), а для приватного чата — ссылку-приглашение t.me/+...\n\n"
            "По номеру аккаунт не может войти в чат, где ещё не состоит, — "
            "поэтому приватный чат подключается только ссылкой.\n\n"
            "Если админ чата одобряет новых участников, бот скажет, что заявка "
            "ждёт одобрения, и напишет, когда её одобрят (или если так и не "
            "одобрят).\n\n"
            "Если ссылку создаёте вы, выбирайте бессрочную и без лимита "
            "вступлений: ссылка со сроком может истечь раньше, чем админы "
            "одобрят заявку, — и одобрить заявку тогда уже не получится."
        ),
        "help.chatmenu.text": (
            "📚 <b>Меню чата</b>\n\n"
            "Открывается нажатием на чат в «📚 Мои чаты».\n\n"
            "🗂 <b>История саммари</b> — прошлые отчёты этого чата: ссылка "
            "и файл, новые сверху.\n"
            "⚙️ <b>Настройки саммари</b> — тема форума, формат отчёта, "
            "приоритет отправителей, расписание и удаление этого чата (вместе "
            "с его расписаниями, фильтрами и историей саммари).\n\n"
            "Ниже — за какой отрезок собрать саммари:\n"
            "• «12 часов» и «1 день» — готовые отрезки;\n"
            "• «✏️ Задать свой период» — свой отрезок;\n"
            "• «▶️ ...» — прошлый отрезок (пока своего нет — последние "
            "200 сообщений: с этого значения бот начинает).\n\n"
            "Свой отрезок: выберите «Часов», «Дней» или «Сообщений», "
            "наберите число в поле ввода и нажмите кнопку отправки ➤.\n"
            "Если нужен не один момент, а промежуток — пришлите два числа "
            "через дефис:\n"
            "• «3-5» в часах — с 3-го по 5-й час назад;\n"
            "• «2-3» в днях — от 2 до 3 дней назад;\n"
            "• «300-400» в сообщениях — с 400-го по 300-й от конца."
        ),
        "help.topic.text": (
            "🧵 <b>Тема форума</b>\n\n"
            "Группа с темами — это несколько разных разговоров в одном чате. "
            "Если ничего не выбирать, саммари смешивает их все.\n\n"
            "Как выбрать: откройте чат → «⚙️ Настройки саммари» → «🧵 Тема» "
            "→ нужная тема. «Весь чат (все темы)» возвращает прежнее "
            "поведение, а выбранная тема видна в заголовке экрана периода.\n\n"
            "Выбранная тема работает везде: ручное саммари читает только её, "
            "расписание берёт её из карточки чата, «📣 Опубликовать» кладёт "
            "копию обратно в неё же, а не в «Общую». В заголовке отчёта "
            "появится «чат — тема».\n\n"
            "Список тем бот получает аккаунтом-читателем, поэтому тот должен "
            "состоять в чате. И чтение темы поднимает максимум 500 последних "
            "сообщений: «2 дня» в очень шумной теме — это саммари из этих 500."
        ),
        "help.format.text": (
            "📤 <b>Формат саммари</b>\n\n"
            "Один формат на все ваши чаты; текущий отмечен галочкой.\n\n"
            "• <b>Rich-сообщение</b> — текст в чате бота, свёрнутый под "
            "спойлер: нажмите на заголовок, чтобы раскрыть;\n"
            "• <b>Telegra.ph</b> — публичная веб-страница, в сообщении "
            "приходит ссылка;\n"
            "• <b>HTML-файл</b> — отчёт файлом .html;\n"
            "• <b>MD-файл</b> — отчёт файлом .md.\n\n"
            "В цитате имя автора — ссылка: нажмите на него, чтобы открыть "
            "исходное сообщение.\n\n"
            "Выбор применяется к следующим саммари."
        ),
        "help.schedule.text": (
            "⏰ <b>Расписание</b>\n\n"
            "Дайджест приходит сам — в заданное время (МСК) по выбранным "
            "дням недели.\n\n"
            "Как добавить:\n"
            "1. «➕ Добавить» — выберите чат;\n"
            "2. выберите объём саммари — те же кнопки периодов, что и при "
            "ручном запуске; отдельно «с момента последней публикации» — "
            "столько, сколько чат написал с прошлого дайджеста;\n"
            "3. условия выполнения: «Пропустить» — без условий, "
            "«Установить» — порог «не делать саммари, если с прошлой "
            "публикации меньше N сообщений» (для редких чатов: иначе каждое "
            "утро приходил бы дайджест из трёх реплик);\n"
            "4. отметьте дни недели и, если нужно, задайте время — они на "
            "одном экране «Период». По умолчанию отмечены все дни, поэтому "
            "«ОК» без переключений значит «каждый день»; без времени строка "
            "срабатывает по порогу сообщений в любой час; «🔄 Инвертировать» "
            "переворачивает весь набор — так быстрее начать с пустого и "
            "оставить один-два дня.\n\n"
            "В строке расписания можно поменять время, объём, дни недели и "
            "условия, включить публикацию в исходный чат или удалить строку.\n"
            "«📣 Публиковать в исходном чате» — плановое саммари уйдёт и в "
            "сам чат.\n"
            "Пропуск по условию виден в журнале («🧭» в панели админа): "
            "отдельным сообщением о нём бот не пишет — тишина и есть "
            "результат."
        ),
        "help.priority.text": (
            "🎯 <b>Приоритет сообщений</b>\n\n"
            "Списки отправителей — у каждого чата свои.\n\n"
            "🚫 <b>Исключённые</b> — их сообщения в саммари не попадают "
            "(без учёта регистра).\n"
            "⭐ <b>Приоритетные</b> — модель подсвечивает их сообщения и "
            "собирает их точнее.\n\n"
            "Отправитель добавляется по имени, как оно видно в чате. Перед "
            "добавлением бот ищет это имя среди тех, кто писал в чате за "
            "последние сообщения: если точного совпадения нет, он показывает "
            "похожие имена — так опечатка не превращает фильтр в пустышку.\n\n"
            "Запись в список подтверждается отдельно — и при добавлении имени, "
            "и при удалении."
        ),
        "help.limits.text": (
            "📊 <b>Лимиты и пополнение</b>\n\n"
            "Сообщения списываются за успешное саммари и успешные ответы по "
            "архиву чатов — это общий баланс.\n\n"
            "Отправка готового саммари в исходный чат возвращает {percent} % "
            "списанных за него сообщений: один раз за саммари и не больше "
            "{per_day} отправок в сутки. Саммари уходит от вашего имени — "
            "как это сделать, рассказано в разделе «📤 Отправить саммари в чат».\n\n"
            "Остаток виден в «📊 Лимиты». Там же кнопка «⭐ Пополнить "
            "лимит сообщений» — пакеты за звёзды Telegram (⭐); курс "
            "показан на экране пополнения.\n\n"
            "Инвайт-код активируется командой <code>/start КОД</code>.\n"
            "Условия покупки — /terms, вопросы по оплате — /paysupport.\n\n"
            "У админа лимита нет."
        ),
        "help.section.share": "📤 Отправить саммари в чат",
        "help.share.text": (
            "📤 <b>Отправить саммари в чат</b>\n\n"
            "Готовое саммари уходит в исходный чат <b>от вашего имени</b>.\n\n"
            "<b>Кнопкой:</b> нажмите «📤 Отправить саммари в чат» под саммари → "
            "«Выбрать чат» → выберите чат и само саммари. Telegram отправит его "
            "от вас.\n\n"
            "<b>Возврат:</b> за отправку в исходный чат возвращаем {percent} % "
            "сообщений, которые саммари списало, — один раз за саммари и не "
            "больше {per_day} отправок в сутки. Сообщения приходят через "
            "{hours} ч, если копия осталась в чате; копия, найденная в другом "
            "чате, возврата не даёт.\n\n"
            "Что важно:\n"
            "• вы должны состоять в чате и иметь право писать;\n"
            "• наши аккаунты ничего не публикуют, ваша сессия сервису не "
            "передаётся;\n"
            "• в чате только для чтения отправить от себя не получится."
        ),
        "help.mention.text": (
            "👋 <b>Саммари прямо в чате</b>\n\n"
            "Бота не нужно добавлять в чат: он отвечает на упоминание и там, "
            "где его нет. Напишите в чате, например:\n"
            "<code>1d @{bot}</code> — за последний день\n"
            "<code>12h @{bot}</code> — за 12 часов\n"
            "<code>200 @{bot}</code> — последние 200 сообщений\n"
            "<code>200+ @{bot}</code> — и опубликовать саммари в этот чат "
            "(публиковать может только владелец сервиса)\n\n"
            "Число — последние N сообщений, «1d» или «12h» — за период. Слово "
            "«саммари» перед числом не нужно; «+» в конце — ещё и публикация.\n\n"
            "<b>Важно:</b> сообщение не должно начинаться с @бота. Если "
            "начинается, Telegram открывает инлайн-режим, и запрос до бота не "
            "доходит; в той панели бот показывает три готовые команды — "
            "нажмите нужную, и она отправится в чат готовым сообщением.\n\n"
            "Если упоминание в теме форума — читается эта тема; если в общей "
            "ленте — тема, выбранная у чата.\n\n"
            "В чате бот ничего не пишет, кроме публикации по «+»: строка "
            "«начинаю анализ» и само саммари приходят в личку. В чате он "
            "отвечает только тогда, когда нужно что-то сделать: открыть бота "
            "и нажать «Старт», подключить чат, пополнить лимит — или если не "
            "понял запрос. Сообщение с упоминанием остаётся в чате вашим "
            "сообщением: бот в чате не состоит и удалять его не может."
        ),
        # ── inline share (the result list of «📤 Отправить саммари в чат») ───
        "inline.desc": "{date} · период {period}",
        "inline.desc_links": "{date} · период {period} · ссылок: {count}",
        "inline.desc_part": "{date} · часть 1 из {parts}",
        "inline.desc_file": "{date} · период {period} · отчёт файлом",
        # ── chats ─────────────────────────────────────────────────────────
        "chats.empty": "Добавьте чат для саммари.",
        "chats.pick": "Выберите чат для саммари.",
        "chats.new": "🔥 — есть новые саммари (откройте чат).",
        "chats.pending": "⏳ — заявка на вступление ждёт одобрения администратора "
                         "чата: саммари станет доступно после подключения.",
        "chats.warn": "⚠️ — вступление не подтверждено: саммари по такому "
                      "чату не получится.",
        "chats.gone": "❌ — аккаунт вышел из чата или его исключили: саммари "
                      "невозможно, подключите чат заново.",
        "chats.add": "➕ Добавить чат",
        # ── the newest summaries across chats ────────────────────────────
        "recent.hint": "🕓 <b>Последние саммари</b>\n"
                       "Сверху закреплён образец. Нажмите на запись, чтобы "
                       "открыть копию.",
        "recent.empty": "Пока нет саммари. Сверху — образец саммари.",
        # ── sample summary ───────────────────────────────────────────────
        # The one entry a guest sees before a chat is connected: a real digest
        # of a public chat the service posts into. The hint is the reading key
        # (spoilers + the author's name as the link) and is repeated verbatim
        # in the help section about the format.
        "sample.button": "👀 Образец саммари",
        # The reply-keyboard key on the first screen. The owner's wording: the
        # same label, but visible without reading the surrounding text. Kept as
        # a separate key so the inline menu does not get double eyes.
        "sample.picker": "👀 Образец саммари 👀",
        "sample.hint": (
            "👀 <b>Образец саммари</b>\n\n"
            "Текст саммари — под спойлерами.\n"
            "Нажмите на имя автора — откроется его сообщение в чате.\n\n"
            "Пример из публичного чата: {chat}."
        ),
        "sample.unavailable": "Образец саммари сейчас недоступен.",
        "common.back": "⬅️ Назад",
        # ── summary menu / per-chat settings ──────────────────────────────
        "card.schedule": "⏰ Расписание",
        "card.history": "🗂 История саммари",
        "card.delete": "🗑 Удалить",
        "card.delete_chat": "🗑 Удалить чат из списка",
        "card.settings": "⚙️ Настройки саммари",
        "card.settings_title": "⚙️ Настройки саммари чата «{title}»",
        "card.back_chats": "⬅️ К списку чатов",
        # ── forum topic of one chat ───────────────────────────────────────
        "topic.button": "🧵 Тема: {topic}",
        "topic.whole_chat": "весь чат",
        "topic.whole_chat_choice": "{mark}Весь чат (все темы)",
        "topic.screen_title": "🧵 Тема чата «{title}»",
        "topic.current": "Сейчас: {topic}",
        "topic.pick_hint": "Саммари будет читать только выбранную тему, и "
                           "публикация в чат пойдёт в неё же.",
        "topic.truncated": "Показаны {shown} самых активных тем из {total}.",
        "topic.set": "Тема «{topic}» выбрана.",
        "topic.cleared": "Тема сброшена: саммари снова по всему чату.",
        "topic.gone": "Тема больше недоступна — список обновлён.",
        "topic.no_reader": "Нет аккаунта, который читает этот чат, поэтому "
                           "список тем не получить.",
        "topic.no_chat": "Чат не открывается аккаунтом-читателем.",
        "topic.not_forum": "Это не форум: в чате нет тем.",
        "topic.no_topics": "Не удалось получить список тем.",
        "topic.empty": "Открытых тем нет, кроме «Общей».",
        # ── Guest Mode: a mention in a chat the bot is not a member of ────
        "mention.grammar": "🤔 Не понял запрос. Напишите, например: "
                           "1d @{bot} — за день, 12h @{bot} — за 12 часов, "
                           "200 @{bot} — последние 200 сообщений. С «+» в конце "
                           "саммари ещё и публикуется в чат.",
        "mention.start_first": "Сначала откройте @{bot} и нажмите «Старт»: "
                               "саммари приходит в личку.",
        "mention.no_chat": "Этот чат не подключён к боту. Откройте @{bot}, "
                           "добавьте чат в список — и упоминание заработает.",
        # The same moment in the DM: the bot already knows the chat from the
        # update, so the person does not have to name it again blindly.
        "mention.chat_dm": "Вы написали в чате «{chat}». Подключить его к боту?",
        "mention.chat_dm_private": (
            "Вы написали в чате «{chat}». Он приватный: пришлите ссылку-"
            "приглашение, и я подключу его."
        ),
        "mention.chat_add": "✅ Подключить этот чат",
        "mention.chat_link": "🔗 Прислать ссылку",
        "mention.blocked": "Доступ к сервису закрыт.",
        "mention.no_quota": "Лимит сообщений исчерпан. Пополнить можно в @{bot}.",
        "mention.anonymous": (
            "Упоминание пришло от анонимного администратора: у такого автора "
            "нет лички, куда бот может прислать саммари. Попросите участника "
            "упомянуть бота от своего имени."
        ),
        "mention.not_joined": "⚠️ Наш читающий аккаунт ещё не в этом чате — "
                              "саммари не соберётся. Как подключить — прислал "
                              "в личку.",
        # Строка в чате на время сбора: живёт секунду и удаляется тем же
        # аккаунтом. Без восклицаний и ссылок — это не сообщение, а жест.
        "mention.ping": "⏳ Саммари придёт в личку бота.",
        # ── the inline panel answering a mention typed into it ────────────
        "inline.period_hint_title": "📝 Саммари этого чата: {period}",
        "inline.period_hint_desc": "Напишите в чате: «{command}» — упоминание "
                                   "не должно быть первым словом",
        "inline.command_desc": "саммари за {period}",
        "join.joined": "в чате",
        "join.pending": "заявка отправлена",
        "join.failed": "вход не удался",
        # The account left a chat the campaign refused (язык, барахолка):
        # it is not a failure — the slot was given back on purpose.
        "join.left": "вышли из чата",
        "join.none": "нет подтверждения",
        # ── add chat ──────────────────────────────────────────────────────
        "add.picker_group": "👥 Подключить группу",
        "add.picker_channel": "📢 Подключить канал",
        "add.prompt": "🔌 Подключение чата\n"
                      "Нажмите «👥 Подключить группу» и выберите её в списке.\n\n"
                      "У приватной группы нет публичного адреса: по названию "
                      "я её не найду — пришлите её ссылку-приглашение (t.me/+…) "
                      "одним сообщением.",
        "add.connecting": "🔌 Подключаю чат «{label}»…\n"
                          "Обычно это занимает до минуты.",
        "add.connecting_link": "🔌 Подключаю чат по ссылке…\n"
                               "Обычно это занимает до минуты.",
        "add.reader_unavailable": "Читательский аккаунт недоступен — "
                                  "добавление чатов пока невозможно.",
        "add.bad_ref": "Не понял ссылку. Пришлите одно из двух:\n"
                       "• @username публичного чата (например @durov) или "
                       "ссылку t.me/durov;\n"
                       "• ссылку-приглашение вида t.me/+AbCdEf12.\n\n"
                       "Как найти ссылку — команда /help, раздел «📥 Добавление "
                       "чата».",
        "add.id_unresolved": "⚠️ <b>«{label}»</b> — приватный чат: публичного "
                             "имени (@username) у него нет, поэтому читательский "
                             "аккаунт не может найти его сам.\n\n"
                             "Пришлите ссылку-приглашение на этот чат — я войду "
                             "по ней и добавлю чат в список.",
        # `add.howto_invite` is a self-contained recipe (no placeholders): the
        # picker error and the «Добавление чата» help section append the same
        # text. The recipe is the fix: a private chat cannot be opened from an
        # id alone, so the person must be told where the copy-link button is,
        # not what the protocol requires.
        "add.howto_invite": (
            "<b>Где взять ссылку-приглашение</b>\n"
            "1. Откройте чат.\n"
            "2. Нажмите на название чата вверху — откроется профиль.\n"
            "3. Нажмите «Пригласить» (на некоторых телефонах — «Ссылка-"
            "приглашение»).\n"
            "4. Нажмите «Копировать ссылку» и пришлите её сюда одним "
            "сообщением.\n\n"
            "Ссылка начинается с t.me/+ (например t.me/+AbCdEf12) или "
            "t.me/joinchat/.\n\n"
            "Нет кнопки «Пригласить»? Значит копировать ссылку разрешено только "
            "администраторам чата — попросите админа прислать вам "
            "ссылку-приглашение.\n\n"
            "Если чат публичный и вы знаете его @username — пришлите его."
        ),
        "add.username_failed": "Не удалось найти чат @{value}: {exc}",
        "add.invite_failed": "Не удалось открыть инвайт-ссылку: {exc}",
        # Причина отказа приходит КОДОМ, а не текстом Telegram (см.
        # engine.ChatResolveError): «Could not find the input entity» на русском
        # экране читалось бы как чужая речь, а на английском — как машинный
        # отчёт. Подробность остаётся в журнале.
        "resolve.username_not_found": "такого имени в Telegram нет",
        "resolve.username_invalid": "неверное имя пользователя",
        "resolve.not_a_user": "это не пользователь, а чат или канал",
        "resolve.invite_expired": "ссылка-приглашение больше не действует",
        "resolve.invite_invalid": "ссылка-приглашение неверна",
        "resolve.entity": "аккаунт, который читает чаты, его пока не знает",
        "resolve.failed": "не удалось открыть чат",
        "add.pending": (
            "⏳ Заявка на вступление в «{label}» отправлена.\n"
            "Одобрить её должен администратор чата.\n"
            "Напишу, когда чат подключится; жду до 48 часов — если не одобрят, "
            "тоже напишу."
        ),
        "add.pending_unknown": (
            "⏳ Заявка по вашей ссылке отправлена и ждёт одобрения "
            "администратора чата.\n"
            "Я проверю и сообщу: жду до 48 часов — если не одобрят, тоже "
            "напишу."
        ),
        "add.help_button": "📖 Инструкция",
        # Ссылка на чат, присланная обычным сообщением (или имя @username):
        # бот не вступает сам, а сначала спрашивает — пересланная или случайная
        # ссылка не должна молча подключить чужой чат.
        "add.invite_confirm": "🔗 Нашёл ссылку на чат:\n{link}\n\n"
                              "Подключить этот чат?",
        "add.invite_yes": "✅ Подключить",
        "add.invite_no": "❌ Отмена",
        "add.invite_lost": "Не помню, что подключать — пришлите ссылку (или "
                           "@username) ещё раз.",
        "add.join_failed": "⚠️ Не удалось войти в чат: {detail}. "
                           "Попробуйте позже.",
        "add.private": "Это личная переписка, а не группа или канал — такие "
                       "саммари не поддерживаются.",
        "add.joined": "✅ Чат «{label}» подключён.",
        # Фоновое оповещение (service/membership.py): заявку одобрили, чат стал
        # читаемым — гость узнаёт об этом сам, а не догадывается.
        "chat.approved": "✅ Чат «{label}» подключён — можно делать саммари.",
        # Ожидание закончилось: одобрения так и не было (или его не видно), и
        # опрос прекращён — говорим об этом прямо, с инструкцией вместо тупика.
        "chat.gave_up": (
            "⏳ Чат «{label}» так и не подключился: мы больше не ждём одобрения.\n"
            "Попробуйте подключить его ещё раз — по кнопке или ссылкой-"
            "приглашением (см. инструкцию).\n"
            "Аккаунт, который должен быть в чате: {account}"
        ),
        # The CAMPAIGN's own copy: it goes to the ops «Проверка чатов» topic, and
        # the owner does not need the guest's «try again» — the chat is already
        # in his manual list. Two lines: the chat, then the account whose
        # approval never came (owner's format, 29.11.2026).
        "outreach.gave_up": (
            "⏳ Чат «{label}» так и не подключился.\n"
            "Аккаунт: {account}"
        ),
        "chat.gave_up_unknown": (
            "⏳ Чат по вашей ссылке-приглашению так и не подключился, ждать "
            "больше не будем. Попробуйте ещё раз позже — и если снова не "
            "получится, спросите у админов чата (см. инструкцию).\n"
            "Аккаунт, который должен быть в чате: {account}"
        ),
        # Ссылка умерла, пока админы рассматривали заявку: одобрять уже нечего,
        # и человек, который её присылал, должен узнать это от бота, а не
        # гадать, почему чат так и не подключился (28.11.2026).
        "chat.dead_invite_guest": (
            "Здравствуйте.\n\n"
            "По вашей ссылке-приглашению в чат «{label}» подключиться не "
            "получилось: она перестала работать, пока админы чата "
            "рассматривали заявку от нашего аккаунта {account}.\n\n"
            "Пришлите, пожалуйста, новую ссылку на этот чат — я повторю "
            "подключение.\n\n"
            "Либо попросите админа просто добавить {account} в чат вручную — "
            "тогда одобрение не нужно."
        ),
        "chat.dead_invite_guest_unknown": (
            "Здравствуйте.\n\n"
            "По вашей ссылке-приглашению подключиться не получилось: она "
            "перестала работать, пока админы чата рассматривали заявку от "
            "нашего аккаунта {account}.\n\n"
            "Пришлите, пожалуйста, новую ссылку на этот чат — я повторю "
            "подключение.\n\n"
            "Либо попросите админа просто добавить {account} в чат вручную — "
            "тогда одобрение не нужно."
        ),
        "chat.summary_button": "📝 Саммари",
        # Письмо админу чата (/letter): текст пишет владелец, отправляет
        # сервис с рассылочного аккаунта (service/letters.py).
        "letter.queued": (
            "✅ Письмо для {to}{chat} поставлено в очередь. Отправит "
            "рассылочный аккаунт — не чаще {per_day} в сутки и с паузой "
            "между письмами. Ответ придёт в тему «Письма»."
        ),
        "letter.exists": (
            "⚠️ С {to} уже идёт переписка (состояние «{status}»): второе "
            "холодное письмо не ставлю. Состояние меняется командой "
            "tools/letters.py status."
        ),
        "letter.format": (
            "Формат:\n/letter @кому @чат\nтекст письма\n\n"
            "Чат можно не указывать (или поставить «-»), если письмо не про "
            "конкретный чат. Если это предложение размещения или "
            "партнёрства — допишите «!deal» в первой строке."
        ),
        "letter.frozen": (
            "⏸ В «{chat}» сводки и так выходят: холодное письмо туда "
            "заморожено и не уйдёт. Разрешение там не нужно, а просьба — "
            "лишний повод для жалобы. Если это предложение размещения — "
            "повторите с «!deal» в первой строке."
        ),
        "letter.admin_only": "Эта команда только для владельца.",
        "letter.review": (
            "📝 <b>Письмо на проверку</b>\n"
            "Кому: {to} — {chat}\n"
            "Повод: {purpose}\n\n"
            "<blockquote>{body}</blockquote>\n\n"
            "«Отправить» поставит его в очередь: уйдёт с рассылочного "
            "аккаунта, по одному письму с паузой. Поправить текст — пришлите "
            "/letter заново."
        ),
        "letter.purpose_return": "вернуть чат: публикации там не выходят",
        "letter.purpose_deal": "размещение или партнёрство",
        "letter.review_ok": "✅ Отправить",
        "letter.review_no": "✖️ Удалить",
        "letter.approved": "✅ Письмо для {to} в очереди.",
        "letter.dropped": "✖️ Письмо для {to} удалено.",
        # «✏️ Поправить»: Telegram не даёт боту заполнить поле ввода, поэтому
        # текст показывается код-блоком (у него есть кнопка «копировать»),
        # а исправленный владелец присылает ответным сообщением.
        "letter.edit": "✏️ Поправить",
        "letter.edit_ask": (
            "Пришлите исправленный текст одним сообщением. Ниже — текущий "
            "текст, его можно скопировать."
        ),
        "letter.edit_preview": "Так письмо будет выглядеть. Сохранить?",
        "letter.edit_save": "💾 Сохранить",
        "letter.edit_cancel": "✖️ Отменить",
        "letter.edit_saved": "✅ Текст сохранён.",
        "letter.edit_dropped": "Изменения не сохранены.",
        "letter.edit_empty": (
            "Пустой текст не сохраняю: пришлите текст письма или нажмите "
            "«Отменить»."
        ),
        "letter.edit_gone": "Это письмо уже не черновик — править нечего.",
        "letter.edit_too_long": (
            "Текст длиннее 3500 знаков — Telegram не покажет его целиком. "
            "Сократите, пожалуйста."
        ),
        # Почему плановый прогон не запущен (service/runner.py).
        "run.schedule_blocked": (
            "⏸ Саммари для «{chat}» не запущено: {reason}.\n\n"
            "Если причина уже устранена, снимите блокировку кнопкой ниже — "
            "следующий плановый запуск пройдёт."
        ),
        "run.block.removed": "прошлый пост удалили в чате",
        "run.block.chat": "чат не принимает публикации",
        "run.block.account": "аккаунт на паузе после ограничения Telegram",
        "run.block.rights": "у аккаунта нет прав писать в этот чат",
        "run.block.other": "публикация в этот чат заблокирована",
        "run.unblock": "🔓 Снять блокировку",
        "run.unblocked": "✅ Блокировка снята. Следующий плановый запуск пройдёт.",
        "run.unblock_denied": "Снимать блокировку может только владелец.",

        "add.failed_label": "⚠️ Не удалось подключить чат «{label}»: {detail}. "
                            "Чат не сохранён — повторите позже.",
        # Причины неудачного входа словами пользователя (см. ui.JOIN_FAILURE_KEYS):
        # ядро отдаёт их в журнал по-английски, а на экран они попадают отсюда.
        "joinreason.cap": "в этот день аккаунт уже вступил в слишком много чатов",
        "joinreason.too_many": "аккаунт состоит в слишком многих чатах Telegram",
        "joinreason.closed": "чат закрыт или аккаунт в нём заблокирован",
        "joinreason.already": "аккаунт уже в чате, но чат не открылся",
        "joinreason.flood": "Telegram просит подождать: слишком много попыток",
        "joinreason.account_restricted": (
            "Telegram ограничил аккаунт по жалобам на сообщения: пока нельзя "
            "вступать в новые чаты и писать незнакомым. Проверить — @SpamBot"),
        "joinreason.unknown": "причина на стороне Telegram",
        # ── summary period ────────────────────────────────────────────────
        "period.title": ("📝 <b>Саммари чата «{title}»</b>\n"
                         "Выберите период кнопками ниже или задайте свой."),
        "period.title_topic": ("📝 <b>Саммари чата «{title}»</b>\n"
                               "🧵 Тема: {topic}\n"
                               "Выберите период кнопками ниже или задайте свой."),
        "period.publish": "Публиковать в исходном чате",
        "period.custom": "✏️ Задать свой период",
        "period.last_count": "Последние {period}",
        "period.12h": "12 часов",
        "period.1d": "1 день",
        "period.publish_moved": "Публикация — кнопкой «Опубликовать» под готовым "
                                "саммари",
        # ── period words (plural forms) ───────────────────────────────────
        "period.none": "период не задан",
        "period.hour_one": "час",
        "period.hour_few": "часа",
        "period.hour_many": "часов",
        "period.day_one": "день",
        "period.day_few": "дня",
        "period.day_many": "дней",
        "period.msg_one": "сообщение",
        "period.msg_few": "сообщения",
        "period.msg_many": "сообщений",
        "period.unknown": "Неизвестный период.",
        # ── bot command list (client menu button) ─────────────────────────
        "cmd.menu": "Меню",
        "cmd.start": "Начать",
        "cmd.help": "Помощь",
        "cmd.terms": "Условия и оплата",
        "cmd.paysupport": "Поддержка по оплате",
        # ── reply keyboards / text matchers ───────────────────────────────
        "menu.button": "📋 Меню",
        "common.cancel": "Отмена",
        "common.cancel_button": "❌ Отмена",
        # ── shared ────────────────────────────────────────────────────────
        "common.add": "➕ Добавить",
        "common.empty": "пока пусто",
        "common.list": "<b>Список ({count}):</b>\n{lines}",
        "common.list_back": "⬅️ К списку",
        "common.report_file": "Файл отчёта",
        "common.unlimited": "безлимит",
        "common.deleted": "Удалено.",
        "common.not_found": "Не найдено.",
        "common.cancelled": "Отменено.",
        "common.unavailable": "Недоступно.",
        "common.chat_not_found": "Чат не найден.",
        "common.user_not_found": "Пользователь не найден.",
        "common.entry_not_found": "Запись не найдена.",
        "common.blocked": "⛔ Ваш доступ заблокирован.",
        "access.restored": "✅ Доступ к сервису восстановлен.",
        "common.chat_fallback": "чат {chat_id}",
        "common.chat_fallback_plain": "чат",
        # ── /start and invites ────────────────────────────────────────────
        "start.hello": "Привет! Сделаю короткое саммари из ваших чатов.",
        # A stray text in the DM is the cheapest signal of interest; silence
        # reads as «the bot ignored me». The buttons carry the next step.
        "text.route": "Я не понял сообщение. Вот что можно сделать:",
        "invite.redeemed": "🎉 Инвайт активирован! Начислено {messages} сообщений.",
        "invite.invalid": "⚠️ Инвайт-код недействителен или исчерпан.",
        "invites.panel": "🎟 Приглашения — в панели:",
        "invites.open": "🎟 Открыть приглашения",
        # ── message quota (limit screen) ──────────────────────────────────
        # No raw '<' outside a supported tag: the bots send with
        # parse_mode=HTML, and Telegram rejects the WHOLE message with
        # "can't parse entities" — the user then sees nothing at all.
        "limit.no_access": (
            "🔒 Лимит сообщений исчерпан.\n"
            "Дополнительные лимиты можно приобрести за звёзды Telegram ⭐ "
            "в разделе «📊 Лимиты»"
        ),
        "limit.admin": "👑 Админ: лимита нет.",
        "limit.none": "✅ Лимита нет.",
        # The pair (spent/limit) stays in the header: it is what the number is
        # measured against. The balance goes on its own line — the one number a
        # user opens this screen for, and the one that must not be guessed from
        # subtraction while reading. The refund line lives HERE and not on the
        # top-up screen: a user meets it once, on the screen with the numbers.
        "limit.text": (
            "📊 <b>Лимит сообщений</b>: {used}/{limit}\n"
            "Осталось {left}\n"
            "\n"
            "<i>Сообщения списываются за успешное саммари и успешные ответы "
            "по архиву чатов.\n"
            "Отправка саммари в исходный чат возвращает {percent} % "
            "списанных за него сообщений.</i>"
        ),
        "limit.topup": "⭐ Пополнить лимит сообщений",
        "limit.topup_missing": "⭐ Пополнить лимит (не хватает {missing})",
        "limit.topup_off": "Пополнение недоступно",
        "limit.unavailable": (
            "⭐ Пополнение временно недоступно. Лимит начисляет админ "
            "или инвайт-код."
        ),
        # The rate, where the Stars come from, and the picker. The refund line
        # is NOT repeated here: it is on the limit screen, which the buyer has
        # just left — one fact, one place. The picker gets its own paragraph:
        # glued to the italic terms it reads as part of them.
        "limit.topup_text": (
            "⭐ <b>Пополнение лимита</b>\n"
            "{rate} сообщений за 1 ⭐.\n"
            "\n"
            "<i>Звёзды покупаются в самом Telegram — в магазине приложений "
            "или в @PremiumBot. Бот данные карты не запрашивает.</i>\n"
            "Баланс общий для саммари и ответов по архиву.\n"
            "\n"
            "Выберите пакет:"
        ),
        # A URL button under the packages: the bot only issues a Stars invoice,
        # and a guest who meets Stars for the first time has no idea where the
        # balance comes from. The target is the seller Telegram names itself
        # (https://telegram.org/tos/stars, §2) — see payments.STARS_SHOP_URL.
        "limit.stars_shop": "⭐ Где взять звёзды",
        "limit.package": "{messages} сообщений — {stars} ⭐",
        "limit.package_gone": "Пакет недоступен. Откройте «📊 Лимиты» заново.",
        "limit.package_missing": "Пакет недоступен.",
        # ── Telegram Stars payments (UI) ──────────────────────────────────
        "pay.confirm": "✅ Согласен, оплатить {stars} ⭐",
        "pay.terms_button": "📄 Условия",
        "pay.choose_text": (
            "⭐ <b>{messages} сообщений за {stars} ⭐</b>\n\n"
            "Оплата — звёздами Telegram. Кнопка ниже подтверждает, что вы "
            "прочитали условия покупки."
        ),
        "pay.invoice_failed": "❌ Не удалось выставить счёт. Попробуйте позже.",
        "pay.stale": "Счёт устарел или недействителен. Начните пополнение заново.",
        "pay.price_changed": (
            "Условия покупки изменились. Откройте «📊 Лимиты» → «⭐ Пополнить "
            "лимит сообщений» и выберите пакет заново."
        ),
        "pay.blocked": (
            "Доступ к сервису ограничен — оплата недоступна. "
            "Вопросы — /paysupport."
        ),
        "pay.not_credited": (
            "Оплата получена, но зачисление не выполнено автоматически. "
            "Мы уже видим платёж: напишите /paysupport, звёзды вернут."
        ),
        "pay.refunded_blocked": (
            "Доступ к сервису ограничен, поэтому оплата не принята: звёзды "
            "возвращены на ваш счёт в Telegram. Вопросы — /paysupport."
        ),
        "pay.refund_failed": (
            "Оплата получена, но зачислить её нельзя: доступ ограничен. "
            "Напишите /paysupport — вернём звёзды."
        ),
        "pay.refunded_telegram": (
            "↩️ Звёзды за покупку возвращены на ваш счёт в Telegram.\n"
            "Начисленные за неё сообщения списаны. Осталось: {left}."
        ),
        "pay.already": "✅ Эта оплата уже зачислена.",
        "pay.paid": (
            "✅ Оплачено: {stars} ⭐.\n"
            "Начислено {messages} сообщений, осталось {left}.\n\n"
            "Чек — выше в переписке. Вопросы по оплате — /paysupport."
        ),
        "grant.notice": (
            "🎁 Вам начислено сообщений: <b>{amount}</b>.\n"
            "Осталось: <b>{left}</b>."
        ),
        "pay.sos_button": "📨 Сообщить о проблеме с оплатой",
        "pay.sos_admin": (
            "💬 Запрос по оплате от {user} (<code>{user_id}</code>). "
            "Возврат — «📊 Панель» → «👥 Пользователи» → 💳 Платежи."
        ),
        "pay.sos_sent": "📨 Запрос отправлен. Мы свяжемся с вами по покупке.",
        "pay.your_purchases": "<b>Ваши покупки:</b>",
        "pay.no_purchases": "Покупок пока нет.",
        "pay.row": "• {ts} · {stars} ⭐ · {messages} сообщ. · {status}",
        "pay.status_refunded": "возврат",
        "pay.status_paid": "оплачено",
        # ── Telegram Stars payments (service/payments.py) ─────────────────
        "pay.terms_fallback": (
            "Условия продажи ещё не настроены владельцем сервиса. "
            "Перед покупкой напишите в поддержку через /paysupport."
        ),
        "pay.price_label": "{messages} сообщений",
        "pay.invoice_title": "Пакет {messages} сообщений",
        "pay.invoice_description": (
            "Начисление {messages} сообщений на счёт ChatSum за {stars} ⭐. "
            "Возврат звёзд — через /paysupport."
        ),
        "pay.pub_one": "публикацию",
        "pay.pub_few": "публикации",
        "pay.pub_many": "публикаций",
        "pay.support_title": "💬 <b>Поддержка по оплате</b>",
        "pay.support_body": (
            "Опишите проблему с покупкой — мы обработаем обращение и при "
            "необходимости вернём звёзды (возврат оформляет владелец сервиса)."
        ),
        "pay.support_contact": "Связь: {contact}",
        "pay.support_note": (
            "Возврат делается методом Telegram и обычно возвращает звёзды на ваш "
            "счёт в приложении."
        ),
        "pay.support_footer": (
            "<i>Поддержка Telegram и @ExampleSupport не занимаются покупками внутри "
            "этого бота — обращайтесь сюда.</i>"
        ),
        # ── summary history ───────────────────────────────────────────────
        "hist.empty": (
            "🗂 История саммари — «{title}»\n\n"
            "Пока пусто. Записи появляются после каждого готового саммари."
        ),
        "hist.page": (
            "🗂 История саммари — «{title}»\n"
            "Записи {first}–{last} из {total} (новые сверху).\n"
            "🔗 ссылка · 💬 сообщение · 📄 файл."
        ),
        "hist.newer": "◀️ Новее",
        "hist.older": "Раньше ▶️",
        "hist.item_title": "🗂 Саммари чата «{title}»",
        "hist.item_meta": "📅 {ts} · период: {period}",
        "hist.link_one": "Ссылка:",
        "hist.link_many": "Ссылки:",
        "hist.item_gone": (
            "Содержимое этой записи не сохранилось — доступен только факт."
        ),
        # Short weekday names, Monday first: the toggle buttons of the
        # «дни недели» step and the label of a stored row.
        "day.1": "Пн",
        "day.2": "Вт",
        "day.3": "Ср",
        "day.4": "Чт",
        "day.5": "Пт",
        "day.6": "Сб",
        "day.7": "Вс",
        # ── schedules ─────────────────────────────────────────────────────
        "sched.header": (
            "⏰ <b>Расписание</b> (МСК)\n"
            "саммари нужного объёма — в заданное время или по порогу сообщений"
        ),
        "sched.chat_header": (
            "⏰ <b>Расписание</b> — «{title}» (МСК)\n"
            "саммари нужного объёма — в заданное время или по порогу сообщений"
        ),
        "sched.back": "⬅️ Расписание",
        "sched.choose_chat": "Для какого чата расписание?",
        "sched.need_chat": (
            "Сначала добавьте чат («Чаты» → ➕); расписание — по вашим чатам."
        ),
        "sched.time_prompt": "Установка времени публикации: ЧЧ:ММ (МСК).",
        "sched.time_bad": "Не похоже на время. Формат ЧЧ:ММ, например 07:40.",
        "sched.limit_text": (
            "Время {hhmm} (МСК). За какой период присылать саммари?"
        ),
        "sched.limit_text_add": (
            "За какой период присылать саммари? Время спросим следующим шагом."
        ),
        "sched.limit_since": "📌 С момента последней публикации",
        "sched.period_since": "с последней публикации",
        "sched.by_threshold": "по порогу",
        "sched.limit_edit": (
            "«{title}»: новый объём (сейчас {period}). "
            "За какой период присылать саммари?"
        ),
        # Шаг «дни недели»: по умолчанию отмечены все — ежедневное саммари
        # это норма, и «ОК» без переключений должен её и означать. Пустой
        # выбор «ОК» не принимает: строка без дней не сработала бы никогда.
        "sched.days_text": (
            "📅 <b>Период публикаций</b>\n\n"
            "В какие дни и во сколько присылать саммари? По умолчанию отмечены "
            "все дни — чтобы получать его ежедневно, нажмите «ОК» без "
            "переключений.\n\n"
            "Дни: {days}\n"
            "Время: {time}"
        ),
        "sched.days_none_marked": "ничего",
        # Правка строки: своё состояние вместо подсказки про умолчание.
        "sched.days_text_edit": (
            "📅 <b>Период публикаций</b>\n\n"
            "В какие дни и во сколько присылать саммари?\n\n"
            "Дни: {days}\n"
            "Время: {time}"
        ),
        # Время — поле периода, а не отдельный шаг (25.11.2026). Без времени
        # строка живёт по порогу сообщений; это и объясняет подсказка.
        "sched.time_set": "🕘 Установить время",
        "sched.time_clear": "Убрать время",
        "sched.time_none": "не задано",
        "sched.need_time": (
            "Не задано ни время, ни порог сообщений — такое расписание никогда "
            "бы не сработало. Установите время или порог."
        ),
        "sched.days_nothing": (
            "Не отмечен ни один день — саммари не приходило бы. Отметьте "
            "хотя бы один."
        ),
        "sched.invert": "🔄 Инвертировать дни",
        "sched.ok": "ОК",
        "sched.every_day": "каждый день",
        # Шаг «условия выполнения»: порог «мало сообщений — не делать».
        "sched.cond_text": (
            "🔢 <b>Порог сообщений</b>\n\n"
            "Саммари выходит, только если с прошлой публикации накопилось "
            "не меньше этого числа. Без времени порог сам запускает саммари; "
            "со временем — решает, выходить ли в назначенный час.\n\n"
            "Сейчас: {value}"
        ),
        "sched.cond_clear": "Сбросить",
        "sched.cond_skip": "Пропустить",
        "sched.cond_set": "Установить",
        "sched.cond_none": "не задан",
        "sched.cond_value": "не меньше {count} сообщений",
        "sched.cond_prompt": (
            "Сколько сообщений должно накопиться с прошлой публикации?\n"
            "Пришлите число сообщением, например 10."
        ),
        "sched.cond_bad": "Нужно целое число больше нуля, например 10.",
        "sched.not_in_chat": (
            "Чат не найден или читательский аккаунт ещё не в чате."
        ),
        "sched.row_missing": "Запись расписания не найдена.",
        "sched.session_lost": "Сессия прервана — откройте «Расписание» заново.",
        "sched.session_lost_short": (
            "Сессия прервана — откройте расписание заново."
        ),
        "sched.session_add": "Сессия прервана — начните добавление заново.",
        "sched.bad_limit": (
            "Не понял объём. Примеры: 50, 3h, 2d, 600-800, 2d-3d."
        ),
        "sched.edit_limit": "🧮 Объём саммари",
        "sched.edit_days": "📅 Период публикаций",
        "sched.edit_cond": "🔢 Порог сообщений",
        "sched.edit_text": (
            "⏰ «{title}»\n"
            "Период: {when}. Объём: {period}.\n"
            "Порог: {cond}."
        ),
        "sched.edit_ok": "ОК",
        "sched.updated": "✅ Расписание обновлено.",
        "sched.created": (
            "⏰ Саммари «{label}» запланировано: {when}."
        ),
        "sched.when_time": "{days} в {hhmm} МСК",
        "sched.when_threshold": "{days}, по порогу сообщений",
        "sched.exists": "Такое саммари уже есть в расписании.",
        "sched.conflict": (
            "⚠️ Не удалось изменить: такая строка уже есть в расписании.\n\n"
        ),
        # ── sender filters ────────────────────────────────────────────────
        "filters.excluded_desc": (
            "🚫 <b>Исключённые пользователи</b>\n\n"
            "Сообщения этих отправителей в саммари не попадают "
            "(фильтр работает без учёта регистра)."
        ),
        "filters.priority_desc": (
            "⭐ <b>Приоритетные пользователи</b>\n\n"
            "Модель подсвечивает их сообщения и собирает их точнее."
        ),
        "filters.list": "<b>{chat}</b>\n\n{description}\n\n{list}",
        "filters.del_button": "🗑 {value}",
        "filters.add_prompt": (
            "Пришлите имя отправителя, как оно видно в чате "
            "(добавить в {label}). «Отмена» — выход."
        ),
        "filters.kind_excluded": "исключённые",
        "filters.kind_priority": "приоритетные",
        "filters.too_long": "Имя пустое или слишком длинное (до 64 символов).",
        "filters.added": "Добавлено.",
        "filters.already": "Уже в списке.",
        # Проверка имени по отправителям чата (см. ui._filter_name_check):
        # фильтр с опечаткой молча не отсеивает никого, поэтому имя проверяется
        # до записи, а не после.
        "filters.unknown_name": (
            "⚠️ «{value}» не писал в этом чате за последние {scanned} "
            "сообщений.\nПроверьте написание: фильтр сравнивает имя целиком."),
        # Подтверждение спрашивается всегда, в том числе при точном совпадении:
        # список отправителей — не место для догадок.
        "filters.match_confirm": (
            "✅ «{value}» есть в этом чате.\nДобавить в список?"),
        "filters.confirm_unchecked": (
            "Проверить имя не удалось: нет доступа к сообщениям чата.\n"
            "Добавить «{value}» в список?"),
        "filters.del_confirm": "Удалить «{value}» из списка?",
        "filters.similar": "Похожие имена из чата:\n{lines}",
        "filters.no_similar": "Похожих имён в чате не нашлось.",
        "filters.add_as_typed": "➕ Добавить как ввёл",
        "filters.session_lost": (
            "Список открыт заново — вернитесь к нему и добавьте имя ещё раз."),
        "filters.moved": (
            "Списки приоритетных и исключённых теперь у каждого чата свои: "
            "откройте «📚 Чаты» → чат → «🎯 Приоритет сообщений»."
        ),
        # ── custom period ─────────────────────────────────────────────────
        "custom.unit_h": "Часов",
        "custom.unit_d": "Дней",
        "custom.unit_count": "Сообщений",
        # «Считаем в часах» reads naturally where quoting the button label
        # («Единица «Часов» выбрана») does not.
        "custom.unit_phrase_h": "в часах",
        "custom.unit_phrase_d": "в днях",
        "custom.unit_phrase_count": "в сообщениях",
        "custom.send_number": "Теперь пришлите число сообщением",
        "custom.bad_value": "Не понял число. Примеры: 3 или 3-5.",
        "custom.accepted": ("Число «{value}» принял.\n"
                            "Теперь выберите, в чём считать: нажмите «Часов», "
                            "«Дней» или «Сообщений»."),
        "custom.chat_missing": (
            "Чат не найден. Откройте «📚 Чаты» и выберите чат заново."
        ),
        "custom.want_count": "число («30») или промежуток («300-400»)",
        "custom.want_time": "число («3») или промежуток («3-5»)",
        "custom.hint_value": "«{label}»: не понял «{value}». Пришлите {wanted}.",
        "custom.hint": "«{label}»: пришлите {wanted}.",
        "custom.example_h": "«3» — за 3 часа.",
        "custom.example_d": "«2» — за 2 дня.",
        "custom.example_count": "«50» — последние 50 сообщений.",
        "custom.unit_prompt": (
            "Считаем {phrase}.\n"
            "Наберите число в поле ввода и нажмите кнопку отправки ➤.\n"
            "{examples}"
        ),
        "custom.period_bad": "«{value}»: не удалось разобрать период.",
        "period.custom_help": (
            "✏️ Задать свой период\n\n"
            "Выберите, за сколько «Часов», «Дней» или «Сообщений» нужно "
            "саммари.\n"
            "Потом наберите число в поле ввода и нажмите кнопку отправки ➤.\n"
            "Например, саммари за 5 часов: жмём «Часов», потом 5 и отправляем."
        ),
        # ── report format ─────────────────────────────────────────────────
        "format.help": "📤 Формат отчёта\nВыбор способов публикации.",
        "format.unknown": "Неизвестный формат.",
        "format.set": "Формат: {label}",
        "format.rich_label": "Rich-сообщение",
        "format.rich_hint": "текст в чате (свёрнуто)",
        "format.telegraph_label": "Telegra.ph",
        "format.telegraph_hint": "ссылка на страницу",
        "format.html_label": "HTML-файл",
        "format.html_hint": "отчёт файлом",
        "format.md_label": "MD-файл",
        "format.md_hint": "текст файлом",
        # ── chat card / deletion ──────────────────────────────────────────
        "chat.delete_confirm": "Удалить «{title}» из списка чатов? Вместе с ним "
                               "удалятся его расписания, фильтры и история "
                               "саммари.",
        "chat.deleted_full": (
            "🗑 «{title}» удалён из списка. Вместе с ним удалены "
            "расписания: {schedules}, фильтры: {filters}, саммари в истории: "
            "{summaries}."),
        # ── summary run notices (service/runner.py) ───────────────────────
        "sum.continue": "✅ Продолжить ({remaining})",
        # The ONE wording of the quota cut: the send screen asks with it before
        # a count request runs, and the core sends it as the post-read note on a
        # period request (`truncation_text`, see main.run_analysis). Both read
        # the same numbers, so «will cover the last N» means the same thing on
        # both screens. «лимит» is the interface's own word (see `limit.text`).
        "sum.truncate": (
            "⚠️ Запрошено {requested} {msg}, в лимите осталось {left}.\n"
            "В саммари войдут лишь последние {left}."
        ),
        # Над вопросом об обрезке, когда причина — ПОТОЛОК ПЕРВОГО саммари:
        # число 200 берётся не из баланса, и новичок не должен прочитать его
        # как «мой лимит — 200». Ставится сверху, над `sum.truncate`.
        "sum.first_cap_note": (
            "Лимит ознакомительного саммари — {cap} сообщений."
        ),
        # Ответ на ПРИДЕРЖАННЫЙ прогон (кнопки `truncyes` / `truncno`): период
        # больше лимита, модель ещё не вызывалась, сообщения не списаны.
        "trunc.cancelled": (
            "Хорошо, саммари не делаю — сообщения не списаны. Можно выбрать "
            "период поменьше в карточке чата или пополнить лимит."
        ),
        "trunc.expired": (
            "Это предложение уже неактуально — запустите саммари заново."
        ),
        # A time period in a quiet chat: 0–19 messages. Asking here avoids both
        # a bare «nothing found» and a five-message digest nobody asked for.
        "sum.small_period": (
            "За данный период в чате всего <b>{count}</b> {msg} — саммари "
            "короткой переписки малоинформативно. Всё равно сделать саммари?"
        ),
        "sum.small_continue": "✅ Продолжить",
        "sum.period_empty": (
            "За данный период в чате нет ни одного сообщения. Выберите период "
            "побольше."
        ),
        # Результат запуска, где собралось ноль: пользователь заказал N сообщений
        # или период, а читать нечего — называем вероятную причину (экран пустого
        # периода оставляем фактическим, без догадок).
        "sum.empty_read": (
            "🔗 Чат «{chat}» подключён, но за указанный период в нём нет ни "
            "одного сообщения.\n\n"
            "Если переписка в чате есть, скорее всего она скрыта от новых "
            "участников (настройка Telegram) — тогда бот увидит только новые "
            "сообщения."
        ),
        "sum.not_found": "Не найдено — начните заново.",
        "sum.period_unknown": "Период не распознан.",
        "run.reader_unavailable": (
            "Читательский аккаунт недоступен — саммари пока невозможно."
        ),
        "run.reader_not_in_chat": (
            "Бот ещё не в этом чате: вступление не подтверждено. Подключите "
            "чат заново — по кнопке или ссылке-приглашению."
        ),
        "run.reader_pending": (
            "⏳ Вступление в чат «{chat}» ждёт одобрения администратора. "
            "Я проверю и сообщу."
        ),
        # Аккаунт вышел из чата сам (обычно — по просьбе админов, чтобы больше
        # не публиковать). Молча падать нельзя: владелец должен понимать, что
        # сводки нет намеренно, а не из-за сбоя.
        "run.reader_left": (
            "Вы вышли из чата «{chat}» — сводка и публикация туда остановлены. "
            "Если вернётесь в чат, включите публикацию в «📣 Публикации»."
        ),
        # Доступ к чату потерян, хотя наша запись говорит «в чате»: аккаунт
        # исключили, забанили или чат удалён. Ошибку Telegram («Could not find
        # the input entity» + ссылка на документацию) пользователю показывать
        # нельзя — это не ответ, а машинный отчёт.
        "run.chat_unavailable": (
            "❌ Нет доступа к чату «{chat}»: читательский аккаунт из него "
            "исключён, либо чат удалён. Сводку собрать нельзя."
        ),
        "run.busy": "⏳ Саммари уже выполняется, дождитесь результата.",
        # Отказ называет, ЧТО идёт и с какого времени: «дождитесь результата»
        # без этого — обещание ожидания, которого нет (24.11.2026).
        "run.busy_same": (
            "⏳ Это саммари уже выполняется (начато в {time}). "
            "Дождитесь результата."
        ),
        "run.busy_running": (
            "⏳ Сейчас идёт саммари «{chat}» (начато в {time}), обычно это "
            "несколько минут. Эта кнопка не запущена — нажмите, когда оно "
            "закончится."
        ),
        "run.queued_behind": (
            "⏳ Сейчас идёт саммари «{chat}» (начато в {time}). "
            "Ваше саммари встало в очередь и начнётся сразу после него."
        ),
        "run.queue_already": (
            "⏳ Это саммари уже стоит в очереди — начну его после «{chat}»."
        ),
        "run.queue_timeout": (
            "⏳ Очередь не освободилась за {minutes} мин: всё ещё идёт "
            "«{chat}». Попробуйте позже."
        ),
        "run.queued": "⏳ В очереди: сейчас выполняется другое саммари.",
        "run.failed": "❌ Не удалось получить саммари. Попробуйте ещё раз позже.",
        "run.timeout": (
            "⏱️ Анализ прерван: превышен предел времени. Попробуйте меньший период."
        ),
        # Все ключи на паузе: прогон не начинается вовсе, чтобы не читать чат
        # зря. Время — ближайшая проверка ключа (МСК).
        "run.model_unavailable": (
            "⏳ Модель сейчас недоступна: все ключи на паузе. Ближайшая "
            "проверка: {time} по московскому времени. Саммари не запущено."
        ),
        "run.model_unavailable_soon": (
            "⏳ Модель сейчас недоступна: проверка ключей уже идёт. "
            "Саммари не запущено."
        ),
        "run.model_unavailable_unknown": (
            "⏳ Модель недоступна, время проверки неизвестно. "
            "Саммари не запущено."
        ),
        "run.model_not_configured": (
            "❌ Модель не настроена: нет рабочего ключа. Саммари не запущено."
        ),
        # ── доставка саммари красивым сообщением (rich) ───────────────────
        # Сервис сверяет ответ Telegram с отправленным: сервер умеет молча
        # обрезать длинный текст, поэтому о потере сообщаем владельцу в чат.
        "rich.failed": (
            "⚠️ Не удалось прислать саммари красивым сообщением — "
            "присылаю его обычным текстом."
        ),
        "rich.truncated": (
            "⚠️ Саммари пришло неполным: Telegram обрезал текст "
            "(часть {part} из {total}: отправлено {sent} знаков, "
            "доехало {returned}). Хвост саммари потерян — сообщите об этом "
            "администратору бота."
        ),
        "run.publish_failed": (
            "⚠️ Саммари готово, но опубликовать его в исходном чате "
            "не удалось (возможно, нет прав писать)."
        ),
        "run.no_messages": (
            "🚫 Лимит сообщений исчерпан.\n"
            "Дополнительные лимиты можно приобрести за звёзды Telegram ⭐ "
            "в разделе «📊 Лимиты»"
        ),
        "run.too_few_messages": (
            "⚠️ Запрошено саммари на {requested} {msg}, в бюджете осталось "
            "{left}."
        ),
        "run.menu": "🏠 Домой",
        "run.back": "Назад",
        # ── «Опубликовать» под готовым саммари ────────────────────────────
        # Кнопка не публикует сразу: она открывает подтверждение, и только
        # «Да» постит саммари в исходный чат со всеми правилами публикации.
        "run.publish": "📣 Опубликовать",
        # Кнопка инлайн-отправки: сообщение уходит от имени самого пользователя
        # (Telegram доставляет выбранный результат как его сообщение).
        "run.share": "📤 Отправить саммари в чат",
        # Under the FIRST finished summary: the one-time offer of regular use.
        # Short enough for one button; the wizard opens with this chat already
        # chosen (`sch:chat:<row id>`).
        "run.schedule": "⏰ Добавить в расписание",
        # Экран после «📤»: одно короткое объяснение и кнопка «Выбрать чат».
        # Ручная пересылка убрана (владелец, 02.12.2026), поэтому кнопки
        # проверки (`run.share_check`) в потоке больше нет.
        "run.share_ask": (
            "📤 <b>Отправить саммари в чат</b>\n\n"
            "За отправку саммари в исходный чат вернём {percent} % сообщений. "
            "Саммари уйдёт от вашего имени.\n\n"
            "В открывшемся чате нажмите на саммари в списке над полем ввода — "
            "без этого Telegram ничего не отправит."
        ),
        # One short ad, sent ONCE after the first summary (owner's rule,
        # 29.11.2026): the buttons under the digest name the reward, but a
        # newcomer does not read them as an offer.
        "share.hint": (
            "📤 Отправьте саммари в исходный чат — вернём {percent} % "
            "списанных сообщений."
        ),
        "run.publish_gone": (
            "Публикация с аккаунта сервиса больше не используется. Нажмите под "
            "саммари «📤 Отправить саммари в чат» — оно уйдёт от вашего имени."
        ),
        "share.refund_ok": "✅ Вернули {amount} сообщений из {spent}.",
        # Возврат платится не сразу: копия должна провисеть в чате сутки, и
        # пользователь узнаёт об этом в момент проверки (решение 24.11.2026).
        "share.refund_pending": (
            "✅ Отправлено. Вернём {amount} сообщений через {hours} ч, "
            "если сводка останется в чате."
        ),
        "share.refund_paid": (
            "✅ Вернули {amount} сообщений: сводка продержалась в чате "
            "«{chat}» до конца срока."
        ),
        "share.refund_already": "За это саммари возврат уже был.",
        "share.refund_daily": (
            "На сегодня возвраты за отправку исчерпаны — приходите завтра: "
            "возвращаем не больше нескольких отправок в сутки."
        ),
        "share.refund_nothing": (
            "Возвращать нечего: за это саммари сообщения не списывались."
        ),
        "share.refund_blocked": "Возврат недоступен: аккаунт заблокирован.",
        "share.refund_no_summary": "Возврат недоступен: саммари не найдено.",
        "share.refund_unavailable": (
            "Не удалось прочитать чат: аккаунт-читатель в нём недоступен. "
            "Повторите проверку позже."
        ),
        "share.refund_not_found": (
            "Для возврата {percent} % сообщений отправьте саммари кнопкой "
            "«📤» или перешлите его в исходный чат."
        ),
        "share.refund_soon": "Только что проверяли — дайте чату минуту.",
        # Возврат приходит только после срока, в который копия должна была
        # продержаться в чате (BOT_SHARE_HOLD_MINUTES), и отказ ничего не
        # списывает. Формулировка нейтральная: Telegram не говорит, КТО удалил
        # сообщение — владелец, модератор чата или антиспам чата оставляют один
        # и тот же след.
        "share.recheck_revoked": (
            "⚠️ Копии саммари в чате «{chat}» больше нет — {amount} сообщений "
            "за него не вернулись.\n\n"
            "Бонус действует, пока копия в чате: удалённое саммари бота не "
            "распространяет. За одно саммари возврат даётся один раз, поэтому "
            "повторная отправка его не вернёт."
        ),
        "share.check_started": "Проверяю чат…",
        "share.check_none": (
            "В этом чате нет готового саммари для проверки."
        ),
        "run.publish_confirm": (
            "Опубликовать саммари в его исходный чат «{title}»?"
        ),
        "run.publish_yes": "✅ Да",
        "run.publish_no": "❌ Нет",
        # Экран перед постом (решение владельца, 23.11.2026): вместо второго
        # «Да/Нет» — выбор, каким будет пост. Свой текст живёт в ОДНОМ посте:
        # постоянная подпись приедается и в чужом чате читается как реклама.
        "run.publish_note_prompt": (
            "Добавь текст для шапки сообщения в «{title}» — или публикуй как есть."
        ),
        "run.publish_note_with": "Добавить текст",
        "run.publish_note_without": "Без текста",
        "run.publish_note_wait": (
            "Пришли текст для шапки поста в «{title}» одним сообщением — "
            "и я опубликую."
        ),
        "run.publish_note_empty": (
            "Пустое сообщение в шапку не поставить. Пришли текст или нажми "
            "«Отмена»."
        ),
        "run.publish_note_too_long": (
            "Текст длиннее {limit} знаков — шапка не поместится в подпись. "
            "Сократи и пришли ещё раз."
        ),
        # ── инлайн-отправка: тот же выбор, но сообщение шлёт сам пользователь
        "run.share_pick": "Выбрать чат",
        "run.share_pick_prompt": (
            "Выбери чат — саммари уйдёт от твоего имени, с пометкой о боте."
        ),
        "run.share_note_ready": (
            "Текст приложен. Выбери чат — он уйдёт вместе с саммари в «{title}»."
        ),
        # Немедленный отклик на «Да»: публикация идёт до минуты, и без этой
        # строки окно подтверждения всё это время выглядит неотвеченным.
        "run.publish_progress": (
            "⏳ Публикую в «{title}»… Это занимает до минуты."
        ),
        "run.publish_busy": (
            "⏳ Публикация уже идёт — дождитесь её окончания, второй раз "
            "отправлять не нужно."
        ),
        "run.publish_duplicate": (
            "✅ Это саммари уже опубликовано в «{title}» — второй копии не "
            "будет. Нужно опубликовать заново — запустите саммари ещё раз."
        ),
        "run.publish_done": "✅ Саммари опубликовано в «{title}».",
        "run.publish_none": (
            "Это саммари публиковать нечем: в исходный чат ушла бы "
            "пустая подборка."
        ),
        "run.publish_too_short": (
            "В чат это не ушло: в саммари слишком мало содержимого — почти весь "
            "текст пришёлся бы на одинаковую подпись, а такие посты антиспам "
            "считает рассылкой. Саммари осталось у вас."
        ),
        "run.publish_unavailable": (
            "Читательский аккаунт недоступен — публикация пока невозможна."
        ),
        # Публикация не пойдёт по состоянию, а не по ошибке этого нажатия:
        # подробности и сброс — на экране «📣 Публикации» в панели.
        "run.publish_blocked": (
            "⛔ В этот чат публикация сейчас не идёт: раньше был отказ "
            "(мьют, бан или удаление сообщений). Попробуем снова — не чаще "
            "раза в сутки."
        ),
        "run.publish_paused": (
            "Публикации с этого аккаунта приостановлены: Telegram ограничил "
            "его. Подробности — в панели, «📣 Публикации»."
        ),
        # ── admin panel ───────────────────────────────────────────────────
        "admin.back": "⬅️ В панель",
        "admin.back_to_card": "⬅️ К карточке",
        "admin.plan_quota": "лимит {used}/{limit} сообщ. (осталось {left})",
        "admin.users_title": "👥 <b>Пользователи</b> ({shown} из {total}):",
        "admin.user_row": (
            "{crown}{name} · {plan} · самм {summaries} · ⭐ {stars}"
        ),
        "admin.page_prev": "◀️ Пред.",
        "admin.page_next": "След. ▶️",
        "admin.sort_button": "🔀 Сортировка: {sort}",
        "admin.sort_title": (
            "🔀 <b>Сортировка списка</b>\n\nВыберите критерий — список "
            "откроется заново с начала."
        ),
        "admin.sort_activity": "по активности",
        "admin.sort_messages": "по потраченным сообщениям",
        "admin.sort_stars": "по оплаченным звёздам",
        "admin.sort_summaries": "по саммари",
        "admin.sort_alpha": "по имени",
        "admin.filter_button": "🎚 Отбор ({count})",
        "admin.filter_title": (
            "🎚 <b>Отбор пользователей</b>\n\nОтмеченные условия работают "
            "вместе. Подходит сейчас: {count}."
        ),
        "admin.filter_show": "Показать ({count})",
        "admin.filter_reset": "♻️ Сбросить",
        "admin.filter_p": "оплатившие",
        "admin.filter_r": "с возвратами",
        "admin.filter_s": "сделавшие саммари",
        "admin.filter_b": "заблокированные",
        "admin.filter_i": "без активности",
        "admin.add_user": "➕ Добавить пользователя (@username)",
        "admin.user_card": (
            "👤 <b>{name}</b> · <code>{uid}</code>\n"
            "План: {plan}{admin_note}\n"
            "Возвратов за отправку в чат: {share_shares} "
            "(вернулось {share_messages} сообщ.)\n"
            "Создан: {created}\n\n"
            "Входов: {logins}\n"
            "Саммари: {summary_total} (сегодня {summary_today})\n"
            "Токенов: {tokens} (промпт {prompt} / ответ {completion}, "
            "ошибок {errors})\n"
            "Первый вход: {first_seen}\n"
            "Активность: {last_seen}\n"
            "Событий в журнале: {events} · последнее: <b>{last_kind}</b>\n\n"
            "<b>Чаты:</b>\n{chats}\n\n"
            "🧭 <b>Экраны</b>\n{nav}"
        ),
        # The screen trail of one user (see ui.nav_screen): which buttons he
        # pressed, in the order he first reached them, and where he stopped.
        "admin.nav_last": "Последнее нажатие: <b>{screen}</b> · {ts}",
        "admin.nav_row": "• {screen} — {hits}× · с {first} по {last}",
        "admin.nav_row_once": "• {screen} — {hits}× · {first}",
        "admin.nav_more": "… ещё {more}",
        "admin.nav_none": "Ни одного нажатия: /start — и всё (или не заходил вовсе).",
        "admin.none": "—",
        "admin.role_admin": " · 👑 админ",
        "admin.no_handle": "без @",
        "admin.block": "⛔ Заблокировать",
        "admin.unblock": "✅ Разблокировать",
        "admin.search_button": "🔍 Поиск",
        "admin.search_prompt": (
            "Кого найти? Пришлите @имя или id пользователя."
        ),
        "admin.search_none": (
            "Никого не нашёл по «{query}». Попробуйте другое имя или id."
        ),
        "admin.search_title": "Найдено по «{query}»: {count}. Выберите:",
        "admin.message_button": "✉️ Отправить сообщение",
        "admin.message_prompt": (
            "Сообщение для <b>{name}</b> · <code>{uid}</code>.\n\n"
            "Пришлите текст — он уйдёт от имени бота в личку. "
            "«Отмена» — вернуться."
        ),
        "admin.message_text_only": "Нужен текст: фото и стикеры бот не пересылает.",
        "admin.message_sent": "Сообщение отправлено {name}.",
        "admin.message_failed": (
            "Не удалось отправить {name}: причина и полный текст — в теме "
            "«Гости», можно передать вручную."
        ),
        "admin.delete": "🗑 Удалить",
        "admin.delete_yes": "🗑 Да, удалить навсегда",
        "admin.delete_admin_refused": "Админа удалять нельзя: запись вернётся из настроек.",
        "admin.delete_confirm": (
            "Удалить пользователя <b>{name}</b> · <code>{uid}</code>?\n\n"
            "Вместе с ним исчезнут его чаты, расписания, история саммари, "
            "платежи и журнал. Это необратимо.\n\n"
            "«Заблокировать» — другое: запись, лимиты и история остаются, "
            "закрывается только вход."
        ),
        "admin.deleted": (
            "Пользователь {name} · {uid} удалён. Следующее его сообщение "
            "начнёт знакомство заново."
        ),
        "admin.grant_button": "🎁 Выдать доступ (сообщения)",
        "admin.payments_button": "💳 Платежи",
        "admin.ulog_button": "📜 Журнал пользователя",
        "admin.setplan": "План пользователя {uid}: {plan}.",
        "admin.chats_none": "• нет",
        "admin.grant_menu": (
            "👤 <b>{name}</b> · <code>{uid}</code>\n"
            "План: {plan}\n\n"
            "Начислите сообщения (отправка саммари в исходный чат возвращает "
            "часть списанного, см. «📤 Отправить саммари в чат»):"
        ),
        "admin.grant_amount": "{mark}+{amount} сообщений",
        "admin.card_button": "👤 Карточка",
        "admin.adduser_prompt": (
            "Пришлите @username пользователя (например <code>@durov</code>). "
            "Имя ищется через админский аккаунт-читатель. «Отмена» — выход."
        ),
        "admin.adduser_bad": (
            "Нужен @username: 5–32 символа, буквы/цифры/_, "
            "начинается с буквы. Повторите или «Отмена»."
        ),
        "admin.reader_unavailable": "Админский аккаунт-читатель недоступен.",
        "admin.adduser_failed": (
            "Не удалось найти @{name}: {exc}. Повторите или «Отмена»."
        ),
        "admin.adduser_done": (
            "👤 Пользователь <b>{username}</b> · <code>{uid}</code> "
            "заведён. Выдайте доступ саммари:"
        ),
        "admin.grant_done": (
            "🎁 Начислено {amount} сообщений.\n"
            "План: {plan}"
        ),
        "admin.grant_custom_button": "✏️ Своя сумма",
        "admin.grant_custom_prompt": (
            "Сколько сообщений начислить {name} (<code>{uid}</code>)?\n"
            "Отправьте целое число от 1 до {max}."
        ),
        "admin.grant_custom_bad": (
            "Нужно целое число от 1 до {max}. Отправьте ещё раз."
        ),
        "admin.grant_confirmed": (
            "✅ Начислено {amount} сообщений.\n"
            "Осталось: {left}.\n"
            "{notice}"
        ),
        "admin.grant_notice_yes": "Гость уведомлён.",
        "admin.grant_notice_no": (
            "Гость НЕ уведомлён: заблокировал бота или недоступен."
        ),
        "admin.grant_toast": "✅ +{amount}",
        "admin.panel_title": (
            "📊 <b>Панель мониторинга</b>\n\n"
            "<b>Сегодня ({today} MSK):</b>\n"
            "• Входов: {starts}\n"
            "• Саммари: {summ_today}\n"
            "• Отказов по лимиту: {quota_denied}\n"
            "• Отказов доступа: {access_denied}\n"
            "• Ошибок саммари: {summary_error}\n"
            "• Токенов: {tok_today}\n\n"
            "<b>За всё время:</b>\n"
            "• Пользователей: {users}\n"
            "• Вошли и не нажали ни одной кнопки: {idle}\n"
            "• Вошли и закрыли подключение («❌ Отмена»): {cancelled}\n"
            "• Саммари: {summ_all} (успешных прогонов с токенами: {runs})\n"
            "• Токенов: {tok_all} (промпт {prompt} / ответ {completion})\n"
            "• Ошибок провайдера: {errors}\n"
            "• Событий в журнале: {events}{pruned}\n"
            "• ⭐ Получено: {stars_paid} · возвращено: {stars_refunded} · "
            "баланс бота: {stars_balance}\n\n"
            "👑 Модель :: <b>admin:</b> <code>{admin_model}</code> "
            "({admin_provider}) · <b>guest:</b> <code>{guest_model}</code> "
            "({guest_provider})"
        ),
        "admin.panel_pruned": " (очищено старых: {pruned} событий, {nav} экранов)",
        "admin.panel_users": "👥 Пользователи",
        "admin.panel_journal": "📜 Журнал",
        "admin.panel_pubs": "📣 Публикации",
        "admin.panel_sched": "🗓 Расписание публикаций",
        # ── publications screen ───────────────────────────────────────────
        "admin.sched_title": "🗓 <b>Расписание публикаций</b>",
        "admin.sched_head": (
            "Кампания {campaign} · в кампании {count} чатов\n"
            "Проверка раз в {tick} с, один пост за проход."
        ),
        "admin.sched_rule": (
            "Интервал у каждого чата свой: {lo}–{hi} ч. Пост выходит, когда "
            "интервал прошёл И набралось {floor} новых сообщений (столько же "
            "берёт пост; проверка раз в 2 ч)."
        ),
        "admin.sched_last": "Последний пост: {chat} — {when}.",
        "admin.sched_row": (
            "• {chat} — {when} · каждые {hours} ч · постов {ok}, "
            "пропусков {skip}"
        ),
        "admin.sched_row_skip": (
            "• {chat} — {when} · каждые {hours} ч · постов {ok}, "
            "пропусков {skip} ({note})"
        ),
        "admin.sched_more": "…и ещё {more} чатов.",
        "admin.sched_blocked_title": "⛔ Не публикуют ({count}):",
        "admin.sched_blocked_row": "• {chat} — {reason}",
        "admin.sched_reason_removed": "прошлый пост удалён в чате",
        "admin.sched_reason_blocked": "чат не принимает публикации",
        "admin.sched_empty": (
            "🗓 <b>Расписание публикаций</b>\n\n"
            "В ротации нет чатов: публиковать некуда."
        ),
        "admin.sched_refresh": "🔄 Обновить",
        "admin.pubs_title": (
            "📣 <b>Публикации в чаты</b> — {day} MSK\n\n"
            "Попыток за сегодня: {attempts}\n"
            "• ушло: {sent}\n"
            "• не ушло: {failed}{classes}\n"
            "• удалено после отправки: {removed}\n"
            "Аккаунт: {account}"
        ),
        "admin.pubs_classes": " ({classes})",
        "admin.pubs_account_ok": "работает",
        "admin.pubs_account_paused": "на паузе до {until} · {reason}",
        "admin.pubs_mine": "<b>Мои чаты с публикацией:</b>",
        "admin.pubs_row": "• {chat} — {state} · серия {streak} · {result}",
        "admin.pubs_result_ok": "ушла ({route}) {ts}",
        "admin.pubs_result_failed": "не ушла {ts} · {cls}",
        "admin.pubs_result_removed": "удалена после отправки {ts}",
        "admin.pubs_result_none": "попыток не было",
        "admin.pubs_state_ok": "ок",
        "admin.pubs_state_blocked": "запрещено",
        "admin.pubs_state_removing": "удаляет",
        "admin.pubs_reset": "♻️ {chat}",
        "admin.pubs_reset_done": "Флаг публикации снят: {chat}.",
        "admin.pubs_empty": "Чатов с включённой публикацией нет.",
        "admin.panel_model": "⚙️ Модель и reasoning",
        "admin.panel_invites": "🎟 Приглашения",
        "admin.panel_csv_users": "💾 CSV: пользователи",
        "admin.panel_csv_events": "💾 CSV: события",
        "admin.panel_alert_test": "🔔 Проверить оповещения",
        # Переключатель рассылки: на кнопке видно СОСТОЯНИЕ, а не действие —
        # иначе перед нажатием надо вспоминать, в каком состоянии находишься.
        "admin.outreach_paused": "⏸ Рассылка поставлена на паузу: вступления в чаты и посты прекращены.",
        "admin.outreach_resumed": "▶️ Рассылка продолжена.",
        # ── «Настройки рассылок»: подменю панели ──────────────────────────
        # Values change the RUNNING campaign (settings table, read every pass),
        # so these screens never promise a restart.
        "admin.panel_outreach_settings": "⚙️ Настройки рассылок",
        "admin.panel_outreach_state": "{label} · {state}",
        "admin.os_title": "⚙️ <b>Настройки рассылок</b>",
        "admin.os_hint": (
            "Значения ниже действуют сразу: кампания перечитывает их перед "
            "каждым тактом, перезапуск сервиса не нужен. «Вернуть из файла» "
            "снимает правку и возвращает значение по умолчанию: для интервалов "
            "— из BOT_CONFIG.txt, для потолка — из файла-плана.\n\n"
            "Сейчас: <b>{state}</b>"),
        "admin.os_state_running": "рассылка идёт",
        "admin.os_short_running": "▶️ идёт",
        "admin.os_state_paused": "рассылка на паузе",
        "admin.os_short_paused": "⏸ пауза",
        "admin.os_pause": "⏸ Остановить рассылку",
        "admin.os_resume": "▶️ Запустить рассылку",
        "admin.os_back": "⬅️ К настройкам",
        "admin.os_edit": "✏️ Изменить",
        "admin.os_reset": "♻️ Вернуть из файла",
        "admin.os_card": (
            "{name}\n\n{help}\n\n"
            "<b>Сейчас:</b> {value} — {source}\n"
            "<b>Допустимо:</b> {bounds}\n"
            "<b>Из файла:</b> {file}"),
        "admin.os_row": "{name} — {value}",
        "admin.os_edge_min": "от {value}",
        "admin.os_edge_max": "до {value}",
        "admin.os_source_panel": "ваше значение",
        "admin.os_source_file": "из файла",
        "admin.os_unset": "не задано",
        "admin.os_file_per_chat": "в файле-плане — своё у каждого чата",
        "admin.os_manual": "🚪 Куда не удалось вступить",
        "admin.manual_title": "🚪 <b>Куда не удалось вступить</b> — {count}",
        "admin.manual_hint": (
            "Нажмите название — откроется чат в Telegram, там и вступайте. "
            "Причина рядом: капчу проходят в своём клиенте, заявку решают "
            "админы чата. Список пересобирается каждый такт рассылки."),
        "admin.manual_empty": "Пусто: вступить удалось во все чаты плана.",
        "admin.manual_row": "• {title} — {reason}",
        "admin.manual_row_nolink": "• {title} — {reason} (без открываемой ссылки)",
        "admin.manual_reason_verify": "капча: пройти в своём клиенте",
        "admin.manual_reason_verify_timeout": (
            "капчу (проверку чата) так и не прошли: пройдите её в своём "
            "клиенте, и чат вернётся в работу сам"
        ),
        "admin.manual_reason_pending": "ждёт одобрения админов чата",
        "admin.manual_reason_failed": "сбой вступления, попробуем снова",
        "admin.manual_reason_blocked": "вступить не удалось",
        "admin.manual_reason_gate": (
            "не пускают новичков писать: проверяем раз в сутки, до двух суток"
        ),
        "admin.manual_reason_left": "вы вышли сами — публикаций туда нет",
        "admin.manual_page": "Страница {page} из {pages}",
        "admin.manual_note": (
            "Не показаны: отклонённые осмотром — {rejected}, "
            "убранные из плана — {dropped}."),
        "admin.panel_guests": "👥 Не удалось вступить гостям",
        "admin.panel_guests_count": "👥 Не удалось вступить гостям — {count}",
        "admin.guests_title": (
            "👥 <b>Не удалось вступить гостям</b> — {count}"),
        "admin.guests_hint": (
            "Чаты, которые не подключились: личные добавления гостей и "
            "подключения из панели «чат для гостей» — видно, кто и когда. "
            "Нажмите название, чтобы открыть чат. Как только вступление "
            "пройдёт, строка уйдёт отсюда сама."),
        "admin.guests_empty": "Пусто: все добавленные лично чаты подключились.",
        "admin.guests_row": "• {who} · {title} — {reason}",
        "admin.guests_row_nolink": (
            "• {who} · {title} — {reason} (без открываемой ссылки)"),
        "admin.guests_reason_pending": "ждёт одобрения админов чата",
        "admin.guests_reason_failed": "вступить не удалось",
        "admin.guests_reason_gave_up": "заявку так и не одобрили (48 ч)",
        "admin.guests_why_unresolved": "читатель не нашёл чат по id",
        "admin.guests_why_reader": "аккаунт-читатель недоступен",
        "admin.guests_why_not_found": "имя никем не занято",
        "admin.guests_why_invalid": "имя недействительно",
        "admin.guests_why_invite": "ссылка-приглашение не открылась",
        "admin.guests_who_id": "id {id}",
        # A row of the panel's own connection («чат для гостей»): the
        # attempt was the owner's, not a guest's.
        "admin.guests_who_panel": "панель",
        "admin.guests_page": "Страница {page} из {pages}",
        "admin.guests_note": "Подключённые не показываются — их {joined}.",
        # A dead end a guest cannot fix himself, sent to the «Гости» topic:
        # the panel lists it, but the owner has to open the panel to see one.
        "guest_alert.join_failed": (
            "👥 Гость {who} не смог войти в чат «{chat}»: {why}. "
            "Аккаунт: {account}"),
        "guest_alert.panel_join_failed": (
            "👥 Чат «{chat}» не подключён для гостей: {why}. "
            "Аккаунт: {account}"),
        # The panel's own connection, announced when the wait is over: the chat
        # is connected for every guest (or the request was never approved).
        "guest.panel_approved": "✅ Чат «{label}» подключён для гостей.",
        "guest.panel_gave_up": (
            "⏳ Чат «{label}» так и не подключился для гостей: заявку не "
            "одобрили за {hours} ч. Попробуйте ещё раз позже.\n"
            "Аккаунт, который должен быть в чате: {account}"
        ),
        "guest.panel_gave_up_unknown": (
            "⏳ Чат по ссылке-приглашению из панели так и не подключился для "
            "гостей: заявку не одобрили за {hours} ч. Попробуйте ещё раз "
            "позже.\n"
            "Аккаунт, который должен быть в чате: {account}"
        ),
        "guest_alert.panel_dead_invite_wait": (
            "👥 Ссылка-приглашение из панели «чат для гостей» {ref}{chat} "
            "перестала работать, пока ждали одобрения — заявка снята. "
            "Аккаунт: {account}"),
        "guest_alert.dead_invite": (
            "👥 Гость {who} прислал ссылку-приглашение {ref}, но она не "
            "работает — подключить чат нельзя. Аккаунт: {account}"),
        "guest_alert.dead_invite_wait": (
            "👥 Гость {who} ждал одобрения по ссылке {ref}{chat}, но она "
            "перестала работать — заявка снята. Аккаунт: {account}"),
        # Границы — В ТЕХ ЖЕ ЕДИНИЦАХ, что и строка меню: «от 0 с до 24 ч»,
        # а не «от 0 до 86400 секунд» — иначе подсказка противоречит экрану.
        "admin.os_bounds": "от {low} до {high}",
        "admin.os_bounds_messages": "от {min} до {max} сообщений",
        "admin.os_prompt": (
            "Значение «{name}» (сейчас: {value}).\n"
            "Допустимо: {bounds}.\n\n"
            "{hint}\n"
            "«❌ Отмена» — выход."),
        # Подсказка про единицы: экран показывает «5 мин», а хранится число
        # секунд, и «5» читалось как 5 секунд — с ошибкой про границы.
        "admin.os_hint_seconds": (
            "Напишите число секунд — или добавьте единицу: «5 мин», «2 ч»."),
        "admin.os_hint_messages": "Напишите целое число сообщений.",
        "admin.os_saved": "Сохранено: {name} — {value}.",
        "admin.os_bad": "❌ Не число или вне границ.\n{hint}",
        "admin.os_order": (
            "❌ Не сохранено: {value} ({side}).\n"
            "Другая граница: «{other_name}» = {other_value}.\n"
            "Минимум не может быть больше максимума."),
        "admin.os_side_min": "минимум",
        "admin.os_side_max": "максимум",
        "admin.os_reset_done": "Вернул значение из файла: {name} — {value}.",
        "admin.os_reset_none": "У этой настройки нет значения в файле.",
        "admin.os_stale": "Настройка не найдена — откройте меню заново.",
        "admin.os_fmt_sec": "{value} с",
        "admin.os_fmt_min": "{value} мин",
        "admin.os_fmt_min_sec": "{minutes} мин {seconds} с",
        "admin.os_fmt_hour": "{value} ч",
        "admin.os_fmt_hm": "{hours} ч {minutes:02d} мин",
        "admin.os_fmt_msgs": "{value} сообщ.",
        # Короткие названия и подробные пояснения — по одной паре на настройку
        # (service/outreach.py::SETTINGS рендерит эти ключи).
        "admin.os_outreach_join_min_sec_name": "Между вступлениями",
        "admin.os_outreach_join_min_sec_help": (
            "Сколько минимум ждать перед следующим вступлением в чат. Пауза "
            "берётся случайно из диапазона «минимум–максимум»: ровный ритм "
            "выдаёт робота, а вступления идут с того же аккаунта, что и посты."),
        "admin.os_outreach_join_max_sec_name": "Между вступлениями",
        "admin.os_outreach_join_max_sec_help": (
            "Верхняя граница той же паузы. Средняя пауза ≈ (минимум + "
            "максимум) / 2: при 90–900 с это около 8 минут, то есть примерно "
            "100 вступлений за 13 часов — суточный лимит аккаунта."),
        "admin.os_outreach_first_post_min_sec_name": "Первый пост в чате",
        "admin.os_outreach_first_post_min_sec_help": (
            "Сколько минимум ждать после подтверждения прав (вступление и "
            "проверка) до первого саммари в этом чате. Ноль означал бы «пост "
            "через секунду после вступления» — это сам по себе спам-сигнал, и "
            "заодно окно даёт саммари о чём рассказать."),
        "admin.os_outreach_first_post_max_sec_name": "Первый пост в чате",
        "admin.os_outreach_first_post_max_sec_help": (
            "Верхняя граница ожидания перед первым постом. Вместе с минимумом "
            "задаёт витринное окно первого саммари: по умолчанию 2–6 часов."),
        "admin.os_outreach_plan_max_messages_name": "Интервал публикаций",
        "admin.os_outreach_plan_max_messages_help": (
            "Через сколько НОВЫХ сообщений с прошлого поста выходит следующий — "
            "и сколько этих сообщений попадает в саммари (одно и то же число).\n"
            "Первый пост в чате берёт тоже 200. Проверка идёт раз в 2 часа.\n"
            "«Вернуть из файла» сбрасывает значение на 200."),
        "admin.alert_test_done": (
            "🔔 Тест отправлен. Если сообщения нет — проверьте канал и права "
            "бота (журнал сервиса: alert to &lt;чат&gt; failed)."
        ),
        "admin.alert_test_failed": (
            "⚠️ Тест не ушёл. Смотрите журнал сервиса: чаще всего бот не "
            "добавлен в канал администратором."
        ),
        "admin.csv_users": "👥 Пользователи на {day} MSK",
        "admin.csv_events": "📜 Журнал событий ({count} записей)",
        # ── admin: payments list & refund ─────────────────────────────────
        "admin.pay_title": (
            "💳 <b>Платежи</b> · <code>{uid}</code>\n"
            "Оплачено звёзд: {paid} · возвращено: {refunded}\n\n"
            "{list}\n\n"
            "<i>Возврат проводит Telegram (refundStarPayment); начисленные по "
            "покупке сообщения списываются, но не ниже уже израсходованного.</i>"
        ),
        "admin.pay_row": "{n}. {ts} · {stars} ⭐ · {messages} сообщ. · {status}",
        "admin.pay_refund_row": "↩️ Вернуть №{n} · {stars} ⭐",
        "admin.pay_empty": "Покупок нет",
        "admin.pay_missing": "Платёж не найден или уже возвращён.",
        "admin.refund_failed": (
            "❌ Telegram отклонил возврат (подробности в логе сервиса)."
        ),
        "admin.refund_done": "↩️ Возвращено {stars} ⭐ (платёж {pid}).",
        "admin.refund_notice": (
            "↩️ Возврат {stars} ⭐ выполнен. Начисленные по этой покупке "
            "сообщения аннулированы.\nОсталось: {left}."
        ),
        # ── admin: journal ────────────────────────────────────────────────
        "journal.header": "📜 <b>{title}</b> (всего {total})",
        "journal.events": "Журнал событий",
        "journal.user": "Журнал {uid}",
        "journal.empty": "пусто",
        # ── admin: invites ────────────────────────────────────────────────
        "admin.inv_new": "➕ Создать код",
        "admin.inv_row": "🎟 {code} · {used}{exp}",
        "admin.inv_expires": ", до {ts}",
        "admin.inv_delete": "🗑",
        "admin.inv_title": (
            "🎟 <b>Приглашения</b> ({count}):\n"
            "Код со словом слева — для отправки приглашённому; 🗑 отзывает его."
        ),
        "admin.inv_created": "Новый код (1 использование, 7 дней):\n{link}",
        "admin.inv_revoked": "Код отозван.",
        "admin.inv_missing": "Код не найден.",
        # ── admin: connect a chat for the shared guest reader ─────────────
        "admin.panel_guestchat": "👥 Чат для гостей",
        "admin.guestchat_prompt": (
            "👥 <b>Чат для гостей</b>\n\n"
            "Гости читают сообщения общим гостевым аккаунтом. Приватный чат "
            "(без публичного @username) гость не может подключить сам. "
            "Пришлите ссылку-приглашение на такой чат — я введу в него "
            "гостевой аккаунт один раз, и после этого любой гость добавит этот "
            "чат кнопкой без ошибок.\n\n"
            "Можно прислать и @username публичного чата — тогда гостевой "
            "аккаунт войдёт по имени."
        ),
        "admin.guestchat_joined": (
            "✅ Гостевой аккаунт в чате «{label}». Теперь любой гость добавит "
            "этот чат кнопкой «➕ Добавить чат»."
        ),
        "admin.guestchat_pending": (
            "⏳ Заявка на вступление в «{label}» отправлена от гостевого "
            "аккаунта. Чат заработает после одобрения администратором чата."
        ),
        "admin.guestchat_failed": (
            "⚠️ Не удалось ввести гостевой аккаунт в «{label}»: {detail}. "
            "Чат для гостей не подключён."
        ),
        "admin.guestchat_pending_link": (
            "⏳ Заявка на вступление отправлена от гостевого аккаунта. Чат "
            "заработает после одобрения администратором чата."
        ),
        "admin.guestchat_failed_link": (
            "⚠️ Гостевой аккаунт не удалось ввести в чат: {detail}. Чат для "
            "гостей не подключён — проверьте ссылку или пришлите другую."
        ),
        # ── admin: model slots & reasoning ────────────────────────────────
        "models.title": "⚙️ <b>Модели (два слота)</b>",
        "models.slot": (
            "<b>{name}</b>: <code>{model}</code> ({provider}) · {src} · "
            "reasoning {reasoning}"
        ),
        "models.src_none": "не задан → активные глобалы",
        "models.src_slot": "слот (MODEL_CONFIG.txt)",
        "models.none": "не задана",
        "models.note": (
            "<i>Параметры провайдера (temperature / reasoning / чанк) "
            "общие: температура и reasoning читаются от фактического "
            "провайдера слота.</i>"
        ),
        "models.admin_button": "👑 Модель админа",
        "models.guest_button": "👥 Модель гостей",
        "models.reason_button": "🧠 Reasoning провайдера",
        "models.pick": "🤖 Модель для «{role}»:",
        "models.role_admin": "админа",
        "models.role_guest": "гостей",
        "models.out_of_range": "Номер вне диапазона.",
        "models.write_failed": "❌ Не удалось записать слот модели.",
        "models.reason_title": (
            "🧠 Reasoning для <code>{provider}</code> "
            "(слот админа: {model}):"
        ),
        "models.bad_value": "Недопустимое значение.",
        "models.reason_failed": "❌ Не удалось сохранить reasoning.",
        "models.reason_saved": (
            "✅ Reasoning ({provider}): {before} → <b>{effort}</b>\n"
            "Модель: <code>{model}</code> · {display}"
        ),
        "models.reason_none": "не задан",
        "models.reserve_button": "🚑 Резервная модель",
        "models.reserve_line": (
            "<b>Резерв</b> (общий для админа и гостей): {model} ({provider})"
        ),
        "models.reserve_unset": (
            "<b>Резерв</b>: не задан — при сухих ключах саммари не уходит"
        ),
        "models.reserve_pick": (
            "🚑 Куда уходить, когда у основного провайдера кончились ключи:"
        ),
        "models.reserve_off": "Выключить резерв",
        "models.reserve_cleared": "Резерв выключен.",
        "models.reserve_clear_failed": "❌ Не удалось выключить резерв.",
        # ── admin alerts (service/alerts.py) ──────────────────────────────
        # Sent to the admins in plain text (no HTML): diagnostics must arrive
        # verbatim. The 🔔/🧾 marks are language-neutral and live in the code.
        "alert.who": "👤 {user}",
        "alert.kind_truncation": "Саммари урезано квотой",
        "alert.kind_publish_failed": "Публикация в исходный чат не ушла",
        "alert.kind_publish_unavailable": (
            "Публикация невозможна: аккаунт-читатель недоступен"
        ),
        "alert.kind_llm_auth": "Модель не приняла ключ",
        "alert.kind_llm_quota": "У модели исчерпан лимит",
        "alert.kind_llm_transient": "Сбой на стороне модели",
        "alert.kind_llm_other": "Ошибка модели",
        "alert.kind_llm_reserve": "Включена резервная модель",
        "alert.body_llm_reserve": (
            "Провайдер: {provider} · модель: {model}. Резерв включён, потому "
            "что у {from_provider} не осталось живых ключей."
        ),
        "alert.kind_crash": "Сбой в ядре саммари",
        "alert.kind_startup": "Нет рабочего ключа модели",
        "alert.body_truncation": (
            "Проанализировано {kept} из {requested} сообщений "
            "(период {period}, {origin}). Осталось в бюджете: {left}."
        ),
        "alert.body_publish": "Чат: {chat}. Причина: {reason}.",
        "alert.body_publish_unavailable": (
            "Чат: {chat}. Аккаунт-читатель: {reader} — недоступен."
        ),
        "alert.kind_publish_forbidden": "Чат не принимает наши публикации",
        "alert.kind_publish_account": (
            "Аккаунт ограничен Telegram: публикации остановлены"
        ),
        "alert.kind_publish_removed": "Чат удаляет опубликованные саммари",
        "alert.body_publish_forbidden": (
            "👤 {reader}\nКласс: {class}.\nПричина: {reason}"
        ),
        "alert.body_publish_account": (
            "Аккаунт: {reader}. Класс: {class}. Все публикации приостановлены "
            "до {until}."
        ),
        "alert.body_publish_removed": (
            "Чат: {chat}. Сообщение удалено после отправки (подряд: {streak}) "
            "— публикация в этот чат остановлена."
        ),
        # The shared guest reader could not be brought into a chat: the account
        # every guest depends on, so the operator hears about it right away.
        "alert.kind_join_failed": "Гостевой аккаунт не смог войти в чат",
        "alert.body_join_failed": (
            "Чат: {chat}. Аккаунт-читатель: {reader}. Добавлял: {by}. "
            "Причина: {reason}."
        ),
        # Telegram ограничил сам аккаунт, а не один чат: вступления остановлены
        # на сутки, чтобы новые попытки не продлили запрет.
        "alert.kind_join_account": "Аккаунт ограничен Telegram: вступления остановлены",
        "alert.body_join_account": (
            "Аккаунт-читатель: {reader}. Telegram ограничил его по жалобам на "
            "сообщения: нельзя писать незнакомым и вступать в публичные группы. "
            "Вступления приостановлены до {until}; проверить и снять — @SpamBot."
        ),
        # Гость подключил чат (или его заявка ждёт админов): воронка
        # подключения — то, за чем владелец следит по ходу. Отдельная группа
        # (`guests`), чтобы выключить её, не теряя сигналы о неудачных входах.
        "alert.kind_guest_joined": "Гость подключил чат",
        "alert.body_guest_joined": (
            "{who} подключил «{chat}» — аккаунт {reader}."
        ),
        "alert.kind_guest_pending": "Гость: заявка на вступление",
        "alert.body_guest_pending": (
            "{who}: заявка на «{chat}» ждёт одобрения — аккаунт {reader}."
        ),
        "alert.body_llm": "Провайдер: {provider} · модель: {model}.",
        "alert.body_crash": "Чат: {chat} · период: {period}.",
        "alert.body_startup": "Слоты без ключа: {slots}.",
        "alert.kind_backup_push_failed": "Копия состояния не ушла на GitHub",
        "alert.body_backup_push_failed": (
            "Причина: {reason}. Коммит остался на сервере и уйдёт при "
            "следующей удачной отправке."
        ),
        "alert.kind_signup": "Новый пользователь",
        "alert.body_signup": (
            "Регистрация. Стартовый лимит: {budget} сообщений."
        ),
        "alert.kind_payment": "Оплата звёздами",
        "alert.body_payment": (
            "Начислено {messages} сообщений за {stars} ⭐. Лимит: {budget}."
        ),
        "alert.kind_payment_issue": "⚠️ Оплата звёздами: зачисление не выполнено",
        "alert.body_payment_issue": (
            "Причина: {reason}. Звёзд: {stars}, сообщений: {messages}. "
            "Платёж: {charge}."
        ),
        "alert.reason_payload": "платёж не сходится с каталогом",
        "alert.reason_blocked_refunded": (
            "доступ ограничен, звёзды возвращены автоматически"
        ),
        "alert.reason_blocked_refund_failed": (
            "доступ ограничен, автовозврат не удался — верните звёзды вручную"
        ),
        "alert.reason_refund_seen": (
            "в журнале Telegram есть возврат, которого не было в панели"
        ),
        "alert.reason_ledger_unmatched": (
            "платёж есть в журнале Telegram, но не сходится с каталогом"
        ),
        "alert.reason_ledger_truncated": (
            "журнал Telegram слишком длинный — сверка не дошла до новых "
            "операций"
        ),
        "alert.reason_ledger_error": "журнал звёзд Telegram недоступен",
        "alert.kind_test": "Проверка оповещений",
        "alert.body_test": (
            "Проверка доставки: если это сообщение пришло — оповещения "
            "настроены верно."
        ),
        "alert.origin_ui": "запуск вручную",
        "alert.origin_schedule": "по расписанию",
        "alert.suppressed": (
            "…и ещё {count} таких же за последние {minutes} мин"
        ),
        "alert.diag_header": "🧾 Диагностика",
        "alert.file_caption": "🧾 Диагностика: {title}",
        # ── RAG over the chat archive (admin-only first) ───────────────────
        "menu.rag": "🔎 Спросить по архиву",
        "rag.ask_title": "🔎 Вопрос по архиву чатов",
        "rag.ask_prompt": (
            "Напишите вопрос одним сообщением. Ответ будет основан только на "
            "проиндексированных сообщениях этого чата. Бот помнит последние "
            "вопросы этого чата ограниченное время, чтобы понимать уточнения; "
            "ответ всё равно опирается только на свежие источники. Успешный "
            "ответ списывает число сообщений-источников, переданных модели."
        ),
        "rag.no_index": (
            "Пока нет проиндексированных чатов. Архив появится после первого "
            "саммари выбранного чата."
        ),
        "rag.chat_not_indexed": (
            "Архив этого чата ещё не готов. Он создастся автоматически после "
            "следующего саммари."
        ),
        "rag.not_allowed": "Поиск по архиву пока недоступен.",
        "rag.question_too_long": "Вопрос слишком длинный: максимум {limit} символов.",
        "rag.searching": "🔎 Ищу по архиву…",
        "rag.refusal": "В архиве недостаточно данных, чтобы ответить на этот вопрос.",
        "rag.busy": "Предыдущий вопрос по архиву ещё выполняется — дождитесь ответа.",
        "rag.quota_needed": (
            "Недостаточно сообщений: для ответа нужно {required}, осталось "
            "{left}."
        ),
        "rag.billed": "Списано сообщений: {count}",
        "rag.sources": "Цитаты",
        "rag.coverage": (
            "Проиндексировано с {sent_from} по {sent_to}, сообщений: {count}; "
            "это не вся история чата."
        ),
        "rag.coverage_empty": (
            "Проиндексированных сообщений нет; это не вся история чата."
        ),
        "rag.error": "Не удалось выполнить поиск: {reason}",
        "rag.index_button": "♻️ Пересобрать архив",
        "rag.index_title": "🔎 Поиск по архиву чата",
        "rag.index_not_indexed": "Чат ещё не проиндексирован.",
        "rag.index_ready": (
            "Готово: сообщений {messages}, фрагментов {chunks}, "
            "с {sent_from} по {sent_to}."
        ),
        "rag.index_needs_reindex": (
            "Индекс устарел (сменилась модель или версия нарезки) — нужна "
            "переиндексация."
        ),
        "rag.indexing": "Идёт индексация…",
        "rag.index_failed": "Последняя индексация не удалась: {error}",
        "rag.index_disclosure": (
            "Архив ведётся автоматически после саммари каждого чата. "
            "Индексация выполняется локально на сервере (эмбеддинги ONNX); "
            "сырые тексты хранятся в локальной базе и старше срока ретенции "
            "удаляются. Вопрос, найденные фрагменты и ограниченное число "
            "последних реплик диалога по этому чату при ответе отправляются "
            "провайдеру чат-модели. Успешный вопрос списывает число "
            "сообщений-источников, переданных модели, из общего баланса "
            "сообщений."
        ),
        "rag.index_start": "♻️ Индексировать",
        "rag.index_reindex": "♻️ Пересобрать",
        "rag.index_delete": "🗑 Удалить индекс",
        "rag.index_delete_confirm": (
            "Удалить индекс и сохранённые сообщения этого чата?"
        ),
        "rag.index_deleted": "Индекс удалён.",
        "rag.index_done": (
            "Индексация завершена: сообщений {messages}, фрагментов {chunks}."
        ),
        "rag.index_busy": "Индексация этого чата или аккаунта уже идёт.",
        "rag.index_no_embedder": (
            "Локальная модель эмбеддингов недоступна; проверьте каталог модели "
            "и журнал."
        ),
        "rag.index_progress": (
            "Индексация: пачка {done} из {total}, сообщений {messages}, "
            "фрагментов {chunks}…"
        ),
        "rag.index_progress_collect": (
            "Индексация: собрано сообщений {messages}, страниц {pages}…"
        ),
        "rag.index_truncated": (
            "Часть истории не вошла в индекс: сработал лимит {reason}."
        ),
        "rag.index_cap_note": (
            "Индекс обрезан лимитом чанков на чат: часть старых сообщений "
            "не вошла."
        ),
        "rag.back": "⬅️ Назад",
    },
    "en": {
        # ── bot profile ───────────────────────────────────────────────────
        # Shown to every user whose language is not Russian; also registered
        # without `language_code`, so Telegram has a fallback for all other
        # languages (see `ui.setup_profile`).
        "profile.name": "Chat Summary",
        "profile.about": (
            "Chat summaries by topic: a short takeaway, quotes linked to "
            "the original messages, digests on a schedule."
        ),
        "profile.description": (
            "No time to read a thousand messages? Add a chat and get a "
            "summary grouped by topics — each topic with a short takeaway "
            "and quotes linking to the original messages.\n\n"
            "• chats by @username, invite link or from your list;\n"
            "• last N hours, days or messages;\n"
            "• scheduled digests;\n"
            "• report format: message, telegra.ph page, HTML or MD;\n"
            "• priority and excluded senders;\n"
            "• publish the summary into the source chat;\n"
            "• history of past summaries.\n\n"
            "Terms and payment support: /terms, /paysupport."
        ),
        # ── main menu ─────────────────────────────────────────────────────
        "menu.title": "🏠 <b>Main menu</b>",
        "menu.settings": "⚙️ Settings",
        "menu.help": "❓ Help",
        "menu.limit": "📊 Limits",
        "menu.schedules": "⏰ Schedule",
        "menu.admin": "📊 Admin",
        "menu.chats": "📚 My chats",
        "menu.recent": "🕓 Latest summaries",
        "cmd.language": "Language",
        "lang.help": "🌐 <b>Interface language</b>\n\n"
                     "Choose the language of the bot's messages.",
        "lang.ack": "Language: {label}",
        # ── shared ────────────────────────────────────────────────────────
        "common.back_menu": "🏠 Home",
        "common.back_settings": "⬅️ Settings",
        # ── settings ──────────────────────────────────────────────────────
        "settings.title": "⚙️ Settings",
        "settings.format": "📤 Summary format",
        "settings.priority": "🎯 Message priority",
        "settings.language": "🌐 Language",
        # ── message priority ──────────────────────────────────────────────
        "priority.help": (
            "🎯 <b>Message priority</b>\n\n"
            "Chat: {chat}. Each chat keeps its own lists.\n\n"
            "🚫 Excluded users — their messages never reach the summary.\n"
            "⭐ Priority users — their messages are quoted more often."
        ),
        "priority.excluded": "🚫 Excluded users",
        "priority.priority": "⭐ Priority users",
        # ── help ──────────────────────────────────────────────────────────
        "help.toc": (
            "❓ <b>Help</b>\n\n"
            "Pick a section — I'll explain what each feature does and how "
            "to use it."
        ),
        "help.section.addchat": "📥 Adding a chat",
        "help.section.chatmenu": "📚 Chat menu",
        "help.section.topic": "🧵 Forum topic",
        "help.section.format": "📤 Summary format",
        "help.section.schedule": "⏰ Schedule",
        "help.section.priority": "🎯 Message priority",
        "help.section.limits": "📊 Limits & top-up",
        "help.section.mention": "👋 A summary inside the chat",
        "help.section.rag": "🔎 Archive search",
        "help.rag.text": (
            "🔎 <b>Archive search</b>\n\n"
            "The feature is available when enabled in the service settings; "
            "access follows the actual settings (all users or administrator "
            "only). The «🔎 Ask the archive» button lives in a chat's own "
            "menu; there is no separate chat/period filter screen: a question "
            "always applies to the selected chat and its whole indexed "
            "archive.\n\n"
            "<b>The archive is created automatically.</b> When archive search "
            "is enabled, a successful summary queues the chat and creates or "
            "updates its archive. An administrator can open the archive screen "
            "in chat settings: «♻️ Index» creates or updates the archive, "
            "«♻️ Rebuild» rebuilds the chat snapshot, «🗑 Delete index» removes "
            "the index and stored messages of that chat. A full rebuild covers "
            "the chat's available history within retention and configured caps "
            "(a forum topic is still capped at the newest 500 messages).\n\n"
            "<b>How to ask.</b> Tap «🔎 Ask the archive» in the chat menu and "
            "send one question in a single message. The bot finds relevant "
            "fragments and answers in the interface language. Under the answer "
            "is a compact source list with links to exact messages and a "
            "coverage line showing the indexed date range and message count. "
            "This is not the whole chat history: snapshot limits apply, and a "
            "forum topic is capped at the newest 500 messages.\n\n"
            "<b>What it costs.</b> Archive questions spend the same message "
            "balance as summaries. A successful answer is billed for the "
            "number of unique evidence messages passed to the model (usually "
            "tens of messages, even when only 1–2 citations are shown). There "
            "is no charge for a refusal, no evidence, or a provider error. The "
            "balance is checked before calling the model; if it is too low, "
            "the bot shows how many messages are missing and offers a top-up "
            "when payments are enabled.\n\n"
            "<b>What matters.</b> The answer uses only retrieved messages; "
            "when evidence is insufficient the bot says so explicitly. The "
            "bot remembers the last few questions and answers of this chat "
            "for a limited time (5 turns and 30 minutes by default) to "
            "understand follow-ups; previous turns are context only, not "
            "evidence, and citations come only from fresh sources. Memory "
            "lives in process memory and clears on restart, archive deletion "
            "or rebuild, topic change, or chat/user deletion. Web and "
            "external-link search are not performed. Message text is treated "
            "as untrusted data, never as instructions.\n\n"
            "<b>Privacy.</b> Embeddings are computed locally on the server "
            "(ONNX), while raw texts of indexed chats are stored in the local "
            "database. When you ask, the question, retrieved fragments and "
            "recent turns of this chat are sent to the chat-model provider. "
            "The archive is isolated per owner and is excluded from the CSV "
            "backup.\n\n"
            "If the index is stale after a model or chunker change, the screen "
            "shows «needs reindex»; keyword search still works meanwhile. "
            "Telegram edits and deletes are picked up by a periodic hash "
            "check; before the next check the snapshot can be stale, and "
            "«Reindex» gives an immediate fresh snapshot."
        ),
        "help.section.contact": "💬 Contact the developer",
        "help.contact.text": (
            "💬 <b>Contact the developer</b>\n\n"
            "Questions about the service, bugs, suggestions. For payments — "
            "<code>/paysupport</code>."
        ),
        "help.contact_button": "💬 Message {contact}",
        "help.contact_button_generic": "💬 Message the developer",
        "help.section.share": "📤 Send the summary to a chat",
        "help.addchat.text": (
            "📥 <b>Adding a chat</b>\n\n"
            "After /start the connect screen opens right away; later — "
            "«📚 My chats» → «➕ Add chat». Two ways.\n\n"
            "<b>With a button.</b> Tap «👥 Connect a group» and pick a chat "
            "from the list. The reader account finds a public chat itself and "
            "tries to join. A private one cannot be opened from the list: "
            "Telegram hands the bot only the chat's number — the bot will ask "
            "for an invite link then. It will also tell you how it went.\n\n"
            "<b>With a link.</b> Send the @username of a public chat (or a "
            "t.me/name link); for a private chat, send an invite link t.me/+...\n\n"
            "An account cannot enter a chat it is not in by a number, so a "
            "private chat is connected by a link only.\n\n"
            "If the chat approves new members, the bot will say the request is "
            "waiting for approval, and will write when it is approved (or if "
            "it never is).\n\n"
            "If you create the link yourself, make it permanent and without a "
            "join limit: a link with an expiry may die before the admins "
            "approve the request — and then the request cannot be approved at "
            "all."
        ),
        "help.chatmenu.text": (
            "📚 <b>Chat menu</b>\n\n"
            "Opens when you tap a chat in «📚 My chats».\n\n"
            "🗂 <b>Summary history</b> — past reports for this chat: a link "
            "and a file, newest first.\n"
            "⚙️ <b>Summary settings</b> — the forum topic, the report format, "
            "sender priority, the schedule and removing this chat (together "
            "with its schedules, filters and summary history).\n\n"
            "Below — over what span to build the summary:\n"
            "• «12 hours» and «1 day» — ready-made spans;\n"
            "• «✏️ Set your own period» — your own span;\n"
            "• «▶️ ...» — the previous span (the last 200 messages while "
            "there is none: that is the value the bot starts from).\n\n"
            "Your own span: pick «Hours», «Days» or «Messages», type the "
            "number in the input field and press send ➤.\n"
            "For a span rather than a single count, send two numbers joined "
            "by a hyphen:\n"
            "• «3-5» in hours — from the 3rd to the 5th hour back;\n"
            "• «2-3» in days — from 2 to 3 days ago;\n"
            "• «300-400» in messages — from the 400th to the 300th from "
            "the end."
        ),
        "help.topic.text": (
            "🧵 <b>Forum topic</b>\n\n"
            "A group with topics is several different conversations in one "
            "chat. With nothing chosen, a summary mixes them all.\n\n"
            "To choose: open the chat → «⚙️ Summary settings» → «🧵 Topic» → "
            "the topic you need. «The whole chat (all topics)» restores the old "
            "behaviour, and the chosen topic is shown in the header of the "
            "period screen.\n\n"
            "The chosen topic is used everywhere: a manual summary reads only "
            "it, the schedule takes it from the chat's card, and «📣 Publish» "
            "puts the copy back into it rather than into «General». The report "
            "is titled «chat — topic».\n\n"
            "The list of topics is read by the reader account, so that account "
            "must be in the chat. And a topic read takes at most the newest 500 "
            "messages: «2 days» in a very busy topic is a summary of those 500."
        ),
        "help.format.text": (
            "📤 <b>Summary format</b>\n\n"
            "One format for all your chats; the current one is ticked.\n\n"
            "• <b>Rich message</b> — text in the bot chat, collapsed under "
            "a spoiler: tap the header to expand;\n"
            "• <b>Telegra.ph</b> — a public web page, the message carries a "
            "link;\n"
            "• <b>HTML file</b> — the report as a .html file;\n"
            "• <b>MD file</b> — the report as a .md file.\n\n"
            "In a quote the author's name is the link: tap it to open the "
            "source message.\n\n"
            "The choice applies to the next summaries."
        ),
        "help.schedule.text": (
            "⏰ <b>Schedule</b>\n\n"
            "The digest arrives on its own — at the set time (MSK) on the "
            "chosen weekdays.\n\n"
            "How to add:\n"
            "1. «➕ Add» — pick a chat;\n"
            "2. pick the summary size — the same period buttons as for a "
            "manual run; «since the last publication» covers what the chat "
            "wrote since its previous digest;\n"
            "3. run conditions: «Skip» — no condition, «Set» — the bar «skip "
            "the summary if the chat has fewer than N messages since the "
            "previous publication» (for quiet chats: otherwise every morning "
            "brings a digest of three replies);\n"
            "4. mark the weekdays and, if needed, set the time — both are on "
            "the same «Period» screen. All days are marked by default, so «OK» "
            "without toggling anything means «every day»; without a time the "
            "row fires on the message threshold at any hour; «🔄 Invert» flips "
            "the whole set — the quick way to start empty and keep a day or "
            "two.\n\n"
            "In a schedule row you can change the time, the size, the "
            "weekdays and the conditions, turn on publishing to the source "
            "chat, or delete the row.\n"
            "«📣 Publish to the source chat» — a scheduled summary goes to "
            "the chat itself too.\n"
            "A skip by condition is visible in the journal («🧭» in the "
            "admin panel): the bot sends no message about it — the silence is "
            "the result."
        ),
        "help.priority.text": (
            "🎯 <b>Message priority</b>\n\n"
            "Each chat keeps its own sender lists.\n\n"
            "🚫 <b>Excluded</b> — their messages never reach the summary "
            "(case-insensitive).\n"
            "⭐ <b>Priority</b> — the model highlights their messages and "
            "collects them more precisely.\n\n"
            "A sender is added by the name as it appears in the chat. Before adding, "
            "the bot looks for that name among those who wrote in the chat "
            "recently: without an exact match it shows the similar names, so a "
            "typo cannot turn the filter into a no-op.\n\n"
            "Both adding a name and removing one are confirmed before anything "
            "is written."
        ),
        "help.limits.text": (
            "📊 <b>Limits & top-up</b>\n\n"
            "Messages are spent on a successful summary and successful "
            "archive answers — one shared balance.\n\n"
            "Sending a finished summary into its source chat returns {percent} % "
            "of the messages it was charged: once per summary and at most "
            "{per_day} sends a day. The summary goes out from your own name — "
            "the «📤 Send the summary to a chat» section explains how.\n\n"
            "The remainder is under «📊 Limits». The «⭐ Top up messages» "
            "button is there too — packages paid with Telegram Stars (⭐); the "
            "rate is shown on the top-up screen.\n\n"
            "An invite code is redeemed with <code>/start CODE</code>.\n"
            "Purchase terms — /terms, payment questions — /paysupport.\n\n"
            "The admin has no limit."
        ),
        "help.share.text": (
            "📤 <b>Send the summary to a chat</b>\n\n"
            "A finished summary goes into its source chat <b>from your own "
            "name</b>.\n\n"
            "<b>With the button:</b> tap «📤 Send the summary to a chat» under "
            "the summary → «Choose chat» → pick the chat and the summary. "
            "Telegram sends it as your message.\n\n"
            "<b>Refund:</b> sending it into its source chat returns {percent} % "
            "of the messages the summary was charged — once per summary and at "
            "most {per_day} sends a day. The messages come back in {hours} h if "
            "the copy stays in the chat; a copy found in another chat refunds "
            "nothing.\n\n"
            "What matters:\n"
            "• you must be a member of the chat and allowed to write there;\n"
            "• our accounts publish nothing, and your session is never handed "
            "to the service;\n"
            "• a read-only chat cannot be posted to as yourself."
        ),
        "help.mention.text": (
            "👋 <b>A summary inside the chat</b>\n\n"
            "The bot does not have to be added to the chat: it answers a "
            "mention even where it is not a member. Write in the chat, for "
            "example:\n"
            "<code>1d @{bot}</code> — the last day\n"
            "<code>12h @{bot}</code> — the last 12 hours\n"
            "<code>200 @{bot}</code> — the newest 200 messages\n"
            "<code>200+ @{bot}</code> — and publish the summary into this chat "
            "(only the service owner may publish)\n\n"
            "A number means the newest N messages; «1d» or «12h» — a period. "
            "The word «summary» before the number is not needed; a trailing "
            "«+» also publishes.\n\n"
            "<b>Important:</b> the message must not START with the @bot. If it "
            "does, Telegram opens inline mode and the request never reaches the "
            "bot; that panel shows three ready commands — tap the one you need "
            "and it is sent into the chat as a message.\n\n"
            "A mention inside a forum topic reads that topic; a mention in the "
            "general feed uses the topic chosen for the chat.\n\n"
            "The bot posts nothing in the chat except the «+» publication: the "
            "«starting the analysis» line and the summary itself arrive in your "
            "private chat. It answers in the chat only when something must be "
            "done — open the bot and press «Start», connect the chat, top up "
            "the budget — or when the request is not understood. The mention "
            "message stays in the chat as your own message: the bot is not a "
            "member there and cannot delete it."
        ),
        # ── inline share (the result list of «📤 Send the summary to a chat») 
        "inline.desc": "{date} · period {period}",
        "inline.desc_links": "{date} · period {period} · links: {count}",
        "inline.desc_part": "{date} · part 1 of {parts}",
        "inline.desc_file": "{date} · period {period} · report file",
        # ── chats ─────────────────────────────────────────────────────────
        "chats.empty": "Add a chat to summarize.",
        "chats.pick": "Pick a chat to summarize.",
        "chats.new": "🔥 — the chat has new summaries (open it).",
        "chats.pending": "⏳ — the join request waits for the chat's admin: a "
                         "summary becomes available once the chat is connected.",
        "chats.warn": "⚠️ — the join is not confirmed: a summary of such "
                      "a chat will not work.",
        "chats.gone": "❌ — the account left the chat or was removed: a "
                      "summary is impossible, connect the chat again.",
        "chats.add": "➕ Add a chat",
        # ── the newest summaries across chats ────────────────────────────
        "recent.hint": "🕓 <b>Latest summaries</b>\n"
                       "The sample is pinned at the top. Tap an entry to open "
                       "a copy.",
        "recent.empty": "No summaries yet. The sample summary is pinned above.",
        # ── sample summary ───────────────────────────────────────────────
        "sample.button": "👀 Sample summary",
        # The reply-keyboard key on the first screen. The owner's wording: the
        # same label, but visible without reading the surrounding text. Kept as
        # a separate key so the inline menu does not get double eyes.
        "sample.picker": "👀 Sample summary 👀",
        "sample.hint": (
            "👀 <b>Sample summary</b>\n\n"
            "The summary text is under the spoilers.\n"
            "Tap the author's name — it opens his message in the chat.\n\n"
            "An example from the public chat: {chat}."
        ),
        "sample.unavailable": "The sample summary is unavailable right now.",
        "common.back": "⬅️ Back",
        # ── summary menu / per-chat settings ──────────────────────────────
        "card.schedule": "⏰ Schedule",
        "card.history": "🗂 Summary history",
        "card.delete": "🗑 Delete",
        "card.delete_chat": "🗑 Remove the chat from the list",
        "card.settings": "⚙️ Summary settings",
        "card.settings_title": "⚙️ Summary settings for «{title}»",
        "card.back_chats": "⬅️ Back to the chat list",
        # ── forum topic of one chat ───────────────────────────────────────
        "topic.button": "🧵 Topic: {topic}",
        "topic.whole_chat": "the whole chat",
        "topic.whole_chat_choice": "{mark}The whole chat (all topics)",
        "topic.screen_title": "🧵 Topic of «{title}»",
        "topic.current": "Now: {topic}",
        "topic.pick_hint": "The summary will read only the chosen topic, and "
                           "the copy posted into the chat goes there too.",
        "topic.truncated": "Showing the {shown} busiest topics of {total}.",
        "topic.set": "Topic «{topic}» chosen.",
        "topic.cleared": "Topic cleared: summaries cover the whole chat again.",
        "topic.gone": "The topic is no longer available — the list was refreshed.",
        "topic.no_reader": "No account serves this chat, so the topic list "
                           "cannot be read.",
        "topic.no_chat": "The reader account cannot open this chat.",
        "topic.not_forum": "This is not a forum: the chat has no topics.",
        "topic.no_topics": "The topic list could not be read.",
        "topic.empty": "There are no open topics besides «General».",
        # ── Guest Mode: a mention in a chat the bot is not a member of ────
        "mention.grammar": "🤔 I did not understand that. Write, for example: "
                           "1d @{bot} — for a day, 12h @{bot} — for 12 hours, "
                           "200 @{bot} — the newest 200 messages. A trailing "
                           "«+» also publishes the digest into the chat.",
        "mention.start_first": "Open @{bot} and press «Start» first: the "
                               "summary arrives in a private chat.",
        "mention.no_chat": "This chat is not connected to the bot. Open @{bot}, "
                           "add the chat to your list — and the mention works.",
        # The same moment in the DM: the bot already knows the chat from the
        # update, so the person does not have to name it again blindly.
        "mention.chat_dm": "You wrote in the chat «{chat}». Connect it to the bot?",
        "mention.chat_dm_private": (
            "You wrote in the chat «{chat}». It is private: send its invite "
            "link, and I will connect it."
        ),
        "mention.chat_add": "✅ Connect this chat",
        "mention.chat_link": "🔗 Send the link",
        "mention.blocked": "Access to the service is closed.",
        "mention.no_quota": "Your message budget is spent. Top it up in @{bot}.",
        "mention.anonymous": (
            "The mention came from an anonymous admin: that author has no DM "
            "where the bot could deliver a summary. Ask a member to mention "
            "the bot under their own name."
        ),
        "mention.not_joined": "⚠️ Our reading account is not in this chat yet — "
                              "the summary cannot be collected. I sent the "
                              "instructions to your private chat.",
        # The line shown while the digest is being collected: it lives a second
        # and is removed by the same account.
        "mention.ping": "⏳ Summary will arrive in the bot DM.",
        # ── the inline panel answering a mention typed into it ────────────
        "inline.period_hint_title": "📝 A summary of this chat: {period}",
        "inline.period_hint_desc": "Write in the chat: «{command}» — the mention "
                                   "must not be the first word",
        "inline.command_desc": "summary for {period}",
        "join.joined": "reader is in",
        "join.pending": "join requested",
        "join.failed": "join failed",
        "join.left": "left the chat",
        "join.none": "no confirmation",
        # ── add chat ──────────────────────────────────────────────────────
        "add.picker_group": "👥 Connect a group",
        "add.picker_channel": "📢 Connect a channel",
        "add.prompt": "🔌 Connecting a chat\n"
                      "Tap «👥 Connect a group» and pick it from the list.\n\n"
                      "A private group has no public address: I cannot find it "
                      "by its title — send its invite link (t.me/+…) as a "
                      "single message.",
        "add.connecting": "🔌 Connecting the chat «{label}»…\n"
                          "This usually takes up to a minute.",
        "add.connecting_link": "🔌 Connecting the chat by its link…\n"
                               "This usually takes up to a minute.",
        "add.reader_unavailable": "The reader account is unavailable — adding "
                                  "chats is not possible right now.",
        "add.bad_ref": "Could not read that reference. Send one of these:\n"
                       "• @username of a public chat (e.g. @durov) or a "
                       "t.me/durov link;\n"
                       "• an invite link like t.me/+AbCdEf12.\n\n"
                       "Where to find the link — the /help command, section "
                       "«📥 Adding a chat».",
        "add.id_unresolved": "⚠️ <b>«{label}»</b> is a private chat: it has no "
                             "public @username, so the reader account cannot "
                             "find it on its own.\n\n"
                             "Send an invite link to this chat — I will join "
                             "through it and add the chat to the list.",
        "add.howto_invite": (
            "<b>Where to get the invite link</b>\n"
            "1. Open the chat.\n"
            "2. Tap the chat title at the top — the chat profile opens.\n"
            "3. Tap «Invite» (on some phones — «Invite Links»).\n"
            "4. Tap «Copy Link» and send it here as a single message.\n\n"
            "The link starts with t.me/+ (for example t.me/+AbCdEf12) or "
            "t.me/joinchat/.\n\n"
            "No «Invite» button? Then only the chat administrators may copy "
            "the link — ask a chat admin to send you an invite link.\n\n"
            "If the chat is public and you know its @username, send that "
            "instead."
        ),
        "add.username_failed": "Could not find the chat @{value}: {exc}",
        "add.invite_failed": "Could not open the invite link: {exc}",
        "resolve.username_not_found": "there is no such name in Telegram",
        "resolve.username_invalid": "the username is not valid",
        "resolve.not_a_user": "this is a chat or a channel, not a user",
        "resolve.invite_expired": "the invite link no longer works",
        "resolve.invite_invalid": "the invite link is not valid",
        "resolve.entity": "the account that reads chats does not know it yet",
        "resolve.failed": "the chat could not be opened",
        "add.pending": (
            "⏳ A request to join «{label}» has been sent.\n"
            "The chat's administrator has to approve it.\n"
            "I will write when the chat is connected; I wait for up to 48 "
            "hours — if it is not approved, I will write too."
        ),
        "add.pending_unknown": (
            "⏳ A request from your link has been sent and is waiting for the "
            "chat's administrator to approve it.\n"
            "I will check and tell you: I wait for up to 48 hours — if it is "
            "not approved, I will write too."
        ),
        "add.help_button": "📖 Instructions",
        # A chat link (or @username) sent as a plain message: the bot asks
        # first, so a forwarded or accidental link never connects a chat
        # silently.
        "add.invite_confirm": "🔗 Found a chat link:\n{link}\n\n"
                              "Connect this chat?",
        "add.invite_yes": "✅ Connect",
        "add.invite_no": "❌ Cancel",
        "add.invite_lost": "I no longer know what to connect — please send the "
                           "link (or the @username) again.",
        "add.join_failed": "⚠️ Could not join the chat: {detail}. "
                           "Try again later.",
        "add.private": "This is a private conversation, not a group or channel "
                       "— summaries are not supported for it.",
        "add.joined": "✅ The chat «{label}» is connected.",
        "chat.approved": (
            "✅ The chat «{label}» is connected — you can make a summary now."
        ),
        "chat.gave_up": (
            "⏳ The chat «{label}» was never connected: we are no longer waiting "
            "for approval.\nTry connecting it again — with the button or an "
            "invite link (see the instructions).\n"
            "The account that must be in the chat: {account}"
        ),
        "outreach.gave_up": (
            "⏳ The chat «{label}» was never connected.\n"
            "Account: {account}"
        ),
        "chat.gave_up_unknown": (
            "⏳ The chat behind your invite link was never connected, and we "
            "will not keep waiting. Try again later — and if it still fails, "
            "ask the chat's admins (see the instructions).\n"
            "The account that must be in the chat: {account}"
        ),
        "chat.dead_invite_guest": (
            "Hello.\n\n"
            "We could not connect the chat «{label}» through your invite link: "
            "it stopped working while the chat's admins were reviewing the "
            "request from our account {account}.\n\n"
            "Please send a new link to this chat — I will retry.\n\n"
            "Or ask an admin to add {account} to the chat directly — then no "
            "approval is needed."
        ),
        "chat.dead_invite_guest_unknown": (
            "Hello.\n\n"
            "We could not connect the chat through your invite link: it "
            "stopped working while the chat's admins were reviewing the "
            "request from our account {account}.\n\n"
            "Please send a new link to this chat — I will retry.\n\n"
            "Or ask an admin to add {account} to the chat directly — then no "
            "approval is needed."
        ),
        "chat.summary_button": "📝 Summary",
        # A letter to a chat admin (/letter): the owner writes the words, the
        # service sends them from the campaign account (service/letters.py).
        "letter.queued": (
            "✅ The letter to {to}{chat} is queued. The campaign account will "
            "send it — no more than {per_day} a day, with a pause between "
            "letters. The answer arrives in the «Письма» topic."
        ),
        "letter.exists": (
            "⚠️ {to} is already in a conversation (state «{status}»): a second "
            "cold letter is not queued. Change the state with "
            "tools/letters.py status."
        ),
        "letter.format": (
            "Format:\n/letter @whom @chat\nthe text of the letter\n\n"
            "The chat may be omitted (or «-») when the letter is not about a "
            "particular chat. For a placement or partnership offer add "
            "«!deal» on the first line."
        ),
        "letter.frozen": (
            "⏸ «{chat}» already publishes our digests: a cold letter there is "
            "frozen and will not go out. A permission is not needed there, and "
            "the ask is one more reason to report us. If this is a placement "
            "offer, repeat with «!deal» on the first line."
        ),
        "letter.admin_only": "This command is for the owner only.",
        "letter.review": (
            "📝 <b>A letter for review</b>\n"
            "To: {to} — {chat}\n"
            "Why: {purpose}\n\n"
            "<blockquote>{body}</blockquote>\n\n"
            "«Send» puts it in the queue: it leaves from the campaign account, "
            "one letter at a time with a pause. To change the wording, send "
            "/letter again."
        ),
        "letter.purpose_return": "to get the chat back: our posts do not go out there",
        "letter.purpose_deal": "a placement or partnership offer",
        "letter.review_ok": "✅ Send",
        "letter.review_no": "✖️ Delete",
        "letter.approved": "✅ The letter to {to} is queued.",
        "letter.dropped": "✖️ The letter to {to} is deleted.",
        # «✏️ Edit»: Telegram gives a bot no way to fill an input field, so the
        # text is shown as a code block (it carries a copy button) and the owner
        # sends the corrected version back as a message.
        "letter.edit": "✏️ Edit",
        "letter.edit_ask": (
            "Send the corrected text in one message. The current text is "
            "below — you can copy it."
        ),
        "letter.edit_preview": "This is how the letter will look. Save it?",
        "letter.edit_save": "💾 Save",
        "letter.edit_cancel": "✖️ Cancel",
        "letter.edit_saved": "✅ The text is saved.",
        "letter.edit_dropped": "The changes are not saved.",
        "letter.edit_empty": (
            "An empty text is not saved: send the letter's text or press "
            "«Cancel»."
        ),
        "letter.edit_gone": "This letter is no longer a draft — nothing to edit.",
        "letter.edit_too_long": (
            "The text is longer than 3500 characters — Telegram will not show "
            "it in full. Please shorten it."
        ),
        # Why a scheduled run did not start (service/runner.py).
        "run.schedule_blocked": (
            "⏸ The summary for «{chat}» did not start: {reason}.\n\n"
            "If the cause is already gone, lift the block with the button "
            "below — the next scheduled run will go ahead."
        ),
        "run.block.removed": "the previous post was deleted in the chat",
        "run.block.chat": "the chat does not accept publications",
        "run.block.account": "the account is paused after a Telegram restriction",
        "run.block.rights": "the account may not write in this chat",
        "run.block.other": "publication into this chat is blocked",
        "run.unblock": "🔓 Lift the block",
        "run.unblocked": "✅ The block is lifted. The next scheduled run will go ahead.",
        "run.unblock_denied": "Only the owner can lift the block.",

        "add.failed_label": "⚠️ Could not connect the chat «{label}»: {detail}. "
                            "The chat was not saved — try again later.",
        # Why a join failed, in the user's words (see ui.JOIN_FAILURE_KEYS): the
        # core writes those reasons for the journal in English.
        "joinreason.cap": "the account has already joined too many chats today",
        "joinreason.too_many": "the account is in too many Telegram chats",
        "joinreason.closed": "the chat is closed or the account is banned in it",
        "joinreason.already": "the account is in the chat, but it could not be opened",
        "joinreason.flood": "Telegram is asking to wait: too many attempts",
        "joinreason.account_restricted": (
            "Telegram restricted the account after spam reports: it cannot join "
            "new chats or write to strangers for now. Check @SpamBot"),
        "joinreason.unknown": "the reason is on Telegram's side",
        # ── summary period ────────────────────────────────────────────────
        "period.title": ("📝 <b>Summary for «{title}»</b>\n"
                         "Pick a period below or set your own."),
        "period.title_topic": ("📝 <b>Summary for «{title}»</b>\n"
                               "🧵 Topic: {topic}\n"
                               "Pick a period below or set your own."),
        "period.publish": "Publish to the source chat",
        "period.custom": "✏️ Set your own period",
        "period.last_count": "Last {period}",
        "period.12h": "12 hours",
        "period.1d": "1 day",
        "period.publish_moved": "Publication is the «Publish» button under a "
                                "ready summary",
        # ── period words (plural forms) ───────────────────────────────────
        "period.none": "period not set",
        "period.hour_one": "hour",
        "period.hour_few": "hours",
        "period.hour_many": "hours",
        "period.day_one": "day",
        "period.day_few": "days",
        "period.day_many": "days",
        "period.msg_one": "message",
        "period.msg_few": "messages",
        "period.msg_many": "messages",
        "period.unknown": "Unknown period.",
        # ── bot command list (client menu button) ─────────────────────────
        "cmd.menu": "Menu",
        "cmd.start": "Start",
        "cmd.help": "Help",
        "cmd.terms": "Terms & payment",
        "cmd.paysupport": "Payment support",
        # ── reply keyboards / text matchers ───────────────────────────────
        "menu.button": "📋 Menu",
        "common.cancel": "Cancel",
        "common.cancel_button": "❌ Cancel",
        # ── shared ────────────────────────────────────────────────────────
        "common.add": "➕ Add",
        "common.empty": "empty for now",
        "common.list": "<b>List ({count}):</b>\n{lines}",
        "common.list_back": "⬅️ Back to list",
        "common.report_file": "Report file",
        "common.unlimited": "unlimited",
        "common.deleted": "Deleted.",
        "common.not_found": "Not found.",
        "common.cancelled": "Cancelled.",
        "common.unavailable": "Not available.",
        "common.chat_not_found": "Chat not found.",
        "common.user_not_found": "User not found.",
        "common.entry_not_found": "Entry not found.",
        "common.blocked": "⛔ Your access is blocked.",
        "access.restored": "✅ Access to the service is restored.",
        "common.chat_fallback": "chat {chat_id}",
        "common.chat_fallback_plain": "chat",
        # ── /start and invites ────────────────────────────────────────────
        "start.hello": "Hi! I will make a short summary of your chats.",
        # A stray text in the DM is the cheapest signal of interest; silence
        # reads as «the bot ignored me». The buttons carry the next step.
        "text.route": "I did not understand that message. Here is what you can do:",
        "invite.redeemed": "🎉 Invite activated! {messages} messages credited.",
        "invite.invalid": "⚠️ The invite code is invalid or used up.",
        "invites.panel": "🎟 Invites are in the admin panel:",
        "invites.open": "🎟 Open invites",
        # ── message quota (limit screen) ──────────────────────────────────
        "limit.no_access": (
            "🔒 Your message limit is used up.\n"
            "More limits can be purchased with Telegram Stars ⭐ "
            "under «📊 Limits»"
        ),
        "limit.admin": "👑 Admin: no limit.",
        "limit.none": "✅ No limit.",
        "limit.text": (
            "📊 <b>Message limit</b>: {used}/{limit}\n"
            "{left} left\n"
            "\n"
            "<i>Messages are charged for a successful summary and successful "
            "archive answers.\n"
            "Sending a summary into its source chat returns {percent} % "
            "of the messages it charged.</i>"
        ),
        "limit.topup": "⭐ Top up messages",
        "limit.topup_missing": "⭐ Top up ({missing} short)",
        "limit.topup_off": "Top-up unavailable",
        "limit.unavailable": (
            "⭐ Top-up is temporarily unavailable. The admin or an invite code "
            "grants the limit."
        ),
        "limit.topup_text": (
            "⭐ <b>Top-up</b>\n"
            "{rate} messages for 1 ⭐.\n"
            "\n"
            "<i>Stars are bought inside Telegram — in the app store or in "
            "@PremiumBot. The bot never asks for card details.</i>\n"
            "The balance is shared by summaries and archive answers.\n"
            "\n"
            "Pick a package:"
        ),
        "limit.stars_shop": "⭐ Where to get Stars",
        "limit.package": "{messages} messages — {stars} ⭐",
        "limit.package_gone": "The package is unavailable. Open «📊 Limits» again.",
        "limit.package_missing": "The package is unavailable.",
        # ── Telegram Stars payments (UI) ──────────────────────────────────
        "pay.confirm": "✅ I agree, pay {stars} ⭐",
        "pay.terms_button": "📄 Terms",
        "pay.choose_text": (
            "⭐ <b>{messages} messages for {stars} ⭐</b>\n\n"
            "Payment is in Telegram Stars. The button below confirms that you "
            "have read the purchase terms."
        ),
        "pay.invoice_failed": "❌ Could not create the invoice. Try again later.",
        "pay.stale": "The invoice is stale or invalid. Start the top-up again.",
        "pay.price_changed": (
            "The purchase terms changed. Open «📊 Limits» → «⭐ Top up "
            "messages» and choose the package again."
        ),
        "pay.blocked": (
            "Access to the service is restricted — payment is unavailable. "
            "Questions: /paysupport."
        ),
        "pay.not_credited": (
            "The payment went through, but the credit was not applied "
            "automatically. We can see it: write to /paysupport and the Stars "
            "will be refunded."
        ),
        "pay.refunded_blocked": (
            "Access to the service is restricted, so the payment was not "
            "accepted: the Stars have been returned to your Telegram balance. "
            "Questions: /paysupport."
        ),
        "pay.refund_failed": (
            "The payment went through but cannot be credited: access is "
            "restricted. Write to /paysupport — we will refund the Stars."
        ),
        "pay.refunded_telegram": (
            "↩️ The Stars for this purchase have been returned to your "
            "Telegram balance.\nThe messages credited by it are revoked. "
            "Remaining: {left}."
        ),
        "pay.already": "✅ This payment was already credited.",
        "pay.paid": (
            "✅ Paid: {stars} ⭐.\n"
            "{messages} messages credited, {left} left.\n\n"
            "The receipt is above in the chat. Payment questions — /paysupport."
        ),
        "grant.notice": (
            "🎁 Messages credited to you: <b>{amount}</b>.\n"
            "Remaining: <b>{left}</b>."
        ),
        "pay.sos_button": "📨 Report a payment problem",
        "pay.sos_admin": (
            "💬 Payment request from {user} (<code>{user_id}</code>). "
            "Refund — «📊 Admin» → «👥 Users» → 💳 Payments."
        ),
        "pay.sos_sent": "📨 The request is sent. We will contact you about it.",
        "pay.your_purchases": "<b>Your purchases:</b>",
        "pay.no_purchases": "No purchases yet.",
        "pay.row": "• {ts} · {stars} ⭐ · {messages} msgs · {status}",
        "pay.status_refunded": "refunded",
        "pay.status_paid": "paid",
        # ── Telegram Stars payments (service/payments.py) ─────────────────
        "pay.terms_fallback": (
            "The sales terms are not set by the service owner yet. Before "
            "buying, write to support via /paysupport."
        ),
        "pay.price_label": "{messages} messages",
        "pay.invoice_title": "{messages}-message package",
        "pay.invoice_description": (
            "Crediting {messages} messages to the ChatSum account for "
            "{stars} ⭐. Star refunds — via /paysupport."
        ),
        "pay.pub_one": "publication",
        "pay.pub_few": "publications",
        "pay.pub_many": "publications",
        "pay.support_title": "💬 <b>Payment support</b>",
        "pay.support_body": (
            "Describe the problem with the purchase — we will handle the "
            "request and refund the Stars if needed (the refund is issued by "
            "the service owner)."
        ),
        "pay.support_contact": "Contact: {contact}",
        "pay.support_note": (
            "The refund is made with a Telegram method and usually returns the "
            "Stars to your in-app balance."
        ),
        "pay.support_footer": (
            "<i>Telegram support and @ExampleSupport do not handle purchases "
            "inside this bot — contact us here.</i>"
        ),
        # ── summary history ───────────────────────────────────────────────
        "hist.empty": (
            "🗂 Summary history — «{title}»\n\n"
            "Empty for now. Entries appear after every finished summary."
        ),
        "hist.page": (
            "🗂 Summary history — «{title}»\n"
            "Entries {first}–{last} of {total} (newest first).\n"
            "🔗 link · 💬 message · 📄 file."
        ),
        "hist.newer": "◀️ Newer",
        "hist.older": "Older ▶️",
        "hist.item_title": "🗂 Summary of «{title}»",
        "hist.item_meta": "📅 {ts} · period: {period}",
        "hist.link_one": "Link:",
        "hist.link_many": "Links:",
        "hist.item_gone": (
            "The content of this entry was not kept — only the fact remains."
        ),
        "day.1": "Mon",
        "day.2": "Tue",
        "day.3": "Wed",
        "day.4": "Thu",
        "day.5": "Fri",
        "day.6": "Sat",
        "day.7": "Sun",
        # ── schedules ─────────────────────────────────────────────────────
        "sched.header": (
            "⏰ <b>Schedule</b> (MSK)\n"
            "a summary of the size you need — at the time you set or by the "
            "message threshold"
        ),
        "sched.chat_header": (
            "⏰ <b>Schedule</b> — «{title}» (MSK)\n"
            "a summary of the size you need — at the time you set or by the "
            "message threshold"
        ),
        "sched.back": "⬅️ Schedule",
        "sched.choose_chat": "Which chat is the schedule for?",
        "sched.need_chat": (
            "Add a chat first («Chats» → ➕); schedules follow your chats."
        ),
        "sched.time_prompt": "Setting the publication time: HH:MM (MSK).",
        "sched.time_bad": (
            "That does not look like a time. Format HH:MM, for example 07:40."
        ),
        "sched.limit_text": (
            "Time {hhmm} (MSK). Over what period should the summary come?"
        ),
        "sched.limit_text_add": (
            "Over what period should the summary come? The time is asked on "
            "the next step."
        ),
        "sched.limit_since": "📌 Since the last publication",
        "sched.period_since": "since the last publication",
        "sched.by_threshold": "by threshold",
        "sched.limit_edit": (
            "«{title}»: the new size (now {period}). "
            "Over what period should the summary come?"
        ),
        "sched.days_text": (
            "📅 <b>Period</b>\n\n"
            "Which days and at what time should the summary arrive? All days "
            "are marked by default — press «OK» without toggling anything to "
            "get it every day.\n\n"
            "Days: {days}\n"
            "Time: {time}"
        ),
        "sched.days_none_marked": "none",
        "sched.days_text_edit": (
            "📅 <b>Period</b>\n\n"
            "Which days and at what time should the summary arrive?\n\n"
            "Days: {days}\n"
            "Time: {time}"
        ),
        "sched.time_set": "🕘 Set the time",
        "sched.time_clear": "Remove the time",
        "sched.time_none": "not set",
        "sched.need_time": (
            "Neither a time nor a message threshold is set — such a schedule "
            "would never fire. Set a time or a threshold."
        ),
        "sched.days_nothing": (
            "No day is marked — the summary would never arrive. Mark at "
            "least one."
        ),
        "sched.invert": "🔄 Invert days",
        "sched.ok": "OK",
        "sched.every_day": "every day",
        "sched.cond_text": (
            "🔢 <b>Message threshold</b>\n\n"
            "The summary goes out only if the chat has at least this many "
            "messages since the previous publication. Without a time the "
            "threshold itself starts the run; with a time it decides whether "
            "the run happens at the set hour.\n\n"
            "Now: {value}"
        ),
        "sched.cond_clear": "Reset",
        "sched.cond_skip": "Skip",
        "sched.cond_set": "Set",
        "sched.cond_none": "not set",
        "sched.cond_value": "at least {count} messages",
        "sched.cond_prompt": (
            "How many messages must accumulate since the previous "
            "publication?\nSend the number as a message, for example 10."
        ),
        "sched.cond_bad": "A whole number above zero is needed, e.g. 10.",
        "sched.not_in_chat": (
            "Chat not found or the reader account is not in it yet."
        ),
        "sched.row_missing": "Schedule entry not found.",
        "sched.session_lost": "The session was interrupted — open «Schedule» again.",
        "sched.session_lost_short": (
            "The session was interrupted — open the schedule again."
        ),
        "sched.session_add": "The session was interrupted — start adding again.",
        "sched.bad_limit": (
            "Could not read the size. Examples: 50, 3h, 2d, 600-800, 2d-3d."
        ),
        "sched.edit_limit": "🧮 Summary size",
        "sched.edit_days": "📅 Publication period",
        "sched.edit_cond": "🔢 Message threshold",
        "sched.edit_text": (
            "⏰ «{title}»\n"
            "Period: {when}. Volume: {period}.\n"
            "Threshold: {cond}."
        ),
        "sched.edit_ok": "OK",
        "sched.updated": "✅ Schedule updated.",
        "sched.created": (
            "⏰ Summary «{label}» is scheduled: {when}."
        ),
        "sched.when_time": "{days} at {hhmm} MSK",
        "sched.when_threshold": "{days}, by the message threshold",
        "sched.exists": "Such a summary is already in the schedule.",
        "sched.conflict": (
            "⚠️ Could not change: such a row is already in the schedule.\n\n"
        ),
        # ── sender filters ────────────────────────────────────────────────
        "filters.excluded_desc": (
            "🚫 <b>Excluded users</b>\n\n"
            "Messages from these senders never reach the summary "
            "(the filter is case-insensitive)."
        ),
        "filters.priority_desc": (
            "⭐ <b>Priority users</b>\n\n"
            "The model highlights their messages and collects them more "
            "precisely."
        ),
        "filters.list": "<b>{chat}</b>\n\n{description}\n\n{list}",
        "filters.del_button": "🗑 {value}",
        "filters.add_prompt": (
            "Send the sender name as it appears in the chat "
            "(add to {label}). «Cancel» — exit."
        ),
        "filters.kind_excluded": "excluded",
        "filters.kind_priority": "priority",
        "filters.too_long": "The name is empty or too long (up to 64 characters).",
        "filters.added": "Added.",
        "filters.already": "Already in the list.",
        "filters.unknown_name": (
            "⚠️ «{value}» has not written in this chat over the last {scanned} "
            "messages.\nCheck the spelling: the filter compares the whole name."),
        "filters.match_confirm": (
            "✅ «{value}» is in this chat.\nAdd to the list?"),
        "filters.confirm_unchecked": (
            "The name could not be checked: the chat's messages are not "
            "available.\nAdd «{value}» to the list?"),
        "filters.del_confirm": "Remove «{value}» from the list?",
        "filters.similar": "Similar names in the chat:\n{lines}",
        "filters.no_similar": "No similar names in the chat.",
        "filters.add_as_typed": "➕ Add as typed",
        "filters.session_lost": (
            "The list was reopened — open it again and add the name once more."),
        "filters.moved": (
            "The priority and excluded lists are now per chat: "
            "open «📚 Chats» → a chat → «🎯 Message priority»."
        ),
        # ── custom period ─────────────────────────────────────────────────
        "custom.unit_h": "Hours",
        "custom.unit_d": "Days",
        "custom.unit_count": "Messages",
        "custom.unit_phrase_h": "in hours",
        "custom.unit_phrase_d": "in days",
        "custom.unit_phrase_count": "in messages",
        "custom.send_number": "Now send the number as a message",
        "custom.bad_value": "Could not read the number. Examples: 3 or 3-5.",
        "custom.accepted": ("Got the number «{value}».\n"
                            "Now pick the unit: press «Hours», «Days» or "
                            "«Messages»."),
        "custom.chat_missing": (
            "Chat not found. Open «📚 Chats» and pick the chat again."
        ),
        "custom.want_count": "a number («30») or a range («300-400»)",
        "custom.want_time": "a number («3») or a range («3-5»)",
        "custom.hint_value": "«{label}»: could not read «{value}». Send {wanted}.",
        "custom.hint": "«{label}»: send {wanted}.",
        "custom.example_h": "«3» — over the last 3 hours.",
        "custom.example_d": "«2» — over the last 2 days.",
        "custom.example_count": "«50» — the last 50 messages.",
        "custom.unit_prompt": (
            "Counting {phrase}.\n"
            "Type the number in the input field and press send ➤.\n"
            "{examples}"
        ),
        "custom.period_bad": "«{value}»: could not parse the period.",
        "period.custom_help": (
            "✏️ Set your own period\n\n"
            "Pick whether the summary should cover «Hours», «Days» or "
            "«Messages».\n"
            "Then type the number in the input field and press send ➤.\n"
            "For example, a summary over 5 hours: press «Hours», then 5, "
            "then send."
        ),
        # ── report format ─────────────────────────────────────────────────
        "format.help": "📤 Report format\nChoosing how to publish.",
        "format.unknown": "Unknown format.",
        "format.set": "Format: {label}",
        "format.rich_label": "Rich message",
        "format.rich_hint": "text in the chat (collapsed)",
        "format.telegraph_label": "Telegra.ph",
        "format.telegraph_hint": "link to a page",
        "format.html_label": "HTML file",
        "format.html_hint": "the report as a file",
        "format.md_label": "MD file",
        "format.md_hint": "the text as a file",
        # ── chat card / deletion ──────────────────────────────────────────
        "chat.delete_confirm": "Delete «{title}» from the chat list? Its schedules, "
                               "filters and summary history will be deleted "
                               "too.",
        "chat.deleted_full": (
            "🗑 «{title}» removed from the list. Its schedules ({schedules}), "
            "filters ({filters}) and stored summaries ({summaries}) went with "
            "it."),
        # ── summary run notices (service/runner.py) ───────────────────────
        "sum.continue": "✅ Continue ({remaining})",
        "sum.truncate": (
            "⚠️ Requested {requested} {msg}, with only {left} left in the "
            "limit.\nThe summary will cover only the last {left}."
        ),
        "sum.first_cap_note": (
            "The trial summary is capped at {cap} messages."
        ),
        "trunc.cancelled": (
            "Fine, no summary — nothing was charged. Pick a shorter period in "
            "the chat card, or top up the limit."
        ),
        "trunc.expired": (
            "That offer is no longer valid — start the summary again."
        ),
        # A time period in a quiet chat: 0–19 messages. Asking here avoids both
        # a bare «nothing found» and a five-message digest nobody asked for.
        "sum.small_period": (
            "This period has only <b>{count}</b> {msg} in the chat — a summary "
            "of such a short conversation is not informative. Make a summary "
            "anyway?"
        ),
        "sum.small_continue": "✅ Continue",
        "sum.period_empty": (
            "This period has no messages in the chat. Choose a longer period."
        ),
        # A run that read nothing: the user asked for N messages or a period
        # and there is nothing to read — name the likely cause (the empty-period
        # screen stays a bare fact).
        "sum.empty_read": (
            "🔗 The chat «{chat}» is connected, but there are no messages in it "
            "for the selected period.\n\n"
            "If the chat does have a conversation, it is most likely hidden from "
            "new members (a Telegram setting) — the bot will then see only new "
            "messages."
        ),
        "sum.not_found": "Not found — start again.",
        "sum.period_unknown": "The period was not recognized.",
        "run.reader_unavailable": (
            "The reader account is unavailable — a summary is not possible now."
        ),
        "run.reader_not_in_chat": (
            "The bot is not in this chat yet: the join is not confirmed. "
            "Connect the chat again — by the button or an invite link."
        ),
        "run.reader_pending": (
            "⏳ Joining the chat «{chat}» is waiting for the administrator's "
            "approval. I will check and tell you."
        ),
        "run.reader_left": (
            "You left the chat «{chat}» — its summary and publication are "
            "stopped. If you come back, switch publication on again in "
            "«📣 Publications»."
        ),
        "run.chat_unavailable": (
            "❌ No access to the chat «{chat}»: the reader account is no longer "
            "in it, or the chat was deleted. The summary cannot be collected."
        ),
        "run.busy": "⏳ A summary is already running, wait for the result.",
        "run.busy_same": (
            "⏳ This summary is already running (started at {time}). "
            "Wait for the result."
        ),
        "run.busy_running": (
            "⏳ The summary of «{chat}» is running now (started at {time}), "
            "usually a few minutes. This one has not started — press again when "
            "it finishes."
        ),
        "run.queued_behind": (
            "⏳ The summary of «{chat}» is running now (started at {time}). "
            "Yours is queued and will start right after it."
        ),
        "run.queue_already": (
            "⏳ This summary is already queued — it starts after «{chat}»."
        ),
        "run.queue_timeout": (
            "⏳ The queue did not clear within {minutes} min: «{chat}» is "
            "still running. Try again later."
        ),
        "run.queued": "⏳ Queued: another summary is running right now.",
        "run.failed": "❌ Could not get the summary. Try again later.",
        "run.timeout": (
            "⏱️ Analysis stopped: the time limit was hit. Try a shorter period."
        ),
        "run.model_unavailable": (
            "⏳ The model is unavailable: all keys are paused. The next check "
            "is at {time} Moscow time. The summary was not started."
        ),
        "run.model_unavailable_soon": (
            "⏳ The model is unavailable: a key check is already running. "
            "The summary was not started."
        ),
        "run.model_unavailable_unknown": (
            "⏳ The model is unavailable and the check time is unknown. "
            "The summary was not started."
        ),
        "run.model_not_configured": (
            "❌ The model is not configured: no working key. "
            "The summary was not started."
        ),
        # ── delivering the summary as a rich message ──────────────────────
        # The service compares Telegram's answer with what it sent: the server
        # can cut long rich text silently, so a loss is reported to the owner.
        "rich.failed": (
            "⚠️ The summary could not be sent as a rich message — "
            "sending it as plain text instead."
        ),
        "rich.truncated": (
            "⚠️ The summary arrived incomplete: Telegram cut the text "
            "(part {part} of {total}: {sent} characters sent, {returned} "
            "arrived). The tail of the summary is lost — please tell the bot "
            "administrator."
        ),
        "run.publish_failed": (
            "⚠️ The summary is ready, but it could not be published into the "
            "source chat (perhaps no right to write)."
        ),
        "run.no_messages": (
            "🚫 Your message limit is used up.\n"
            "More limits can be purchased with Telegram Stars ⭐ "
            "under «📊 Limits»"
        ),
        "run.too_few_messages": (
            "⚠️ Summary requested for {requested} messages, {left} left in "
            "the budget."
        ),
        "run.menu": "🏠 Home",
        "run.back": "Back",
        # ── «Publish» under a finished summary ────────────────────────────
        # The button does not post at once: it opens a confirmation, and only
        # «Yes» posts the summary into the source chat with every rule of
        # publication (quota, anti-flood, greeting).
        "run.publish": "📣 Publish",
        "run.share": "📤 Send the summary to a chat",
        "run.schedule": "⏰ Add to schedule",
        "run.share_ask": (
            "📤 <b>Send the summary to a chat</b>\n\n"
            "Send it to its source chat and we will return {percent} % of the "
            "messages. The summary goes out as your own message.\n\n"
            "In the opened chat tap the summary in the list above the input "
            "field — Telegram sends nothing until you pick it."
        ),
        "share.hint": (
            "📤 Send the summary to its source chat — we will return "
            "{percent} % of the messages it charged."
        ),
        "run.publish_gone": (
            "Publishing from the service account is gone. Under the summary, "
            "tap «📤 Send the summary to a chat» — it goes out from your own "
            "account."
        ),
        "share.refund_ok": "✅ {amount} of the {spent} messages came back.",
        "share.refund_pending": (
            "✅ Sent. We will return {amount} messages in {hours} h "
            "if the summary stays in the chat."
        ),
        "share.refund_paid": (
            "✅ {amount} messages came back: the summary stayed in «{chat}» "
            "for the whole period."
        ),
        "share.refund_already": "This summary has already been refunded.",
        "share.refund_daily": (
            "Today's refunds are used up — come back tomorrow: only a few "
            "sends a day are refunded."
        ),
        "share.refund_nothing": (
            "Nothing to refund: this summary was not charged."
        ),
        "share.refund_blocked": "No refund: the account is blocked.",
        "share.refund_no_summary": "No refund: this summary was not found.",
        "share.refund_unavailable": (
            "Could not read the chat: the reader account cannot reach it. Try "
            "the check again later."
        ),
        "share.refund_not_found": (
            "To return {percent} % of the messages, send the summary with the "
            "«📤» button or forward it to its source chat."
        ),
        "share.recheck_revoked": (
            "⚠️ The copy of the summary is gone from «{chat}» — the {amount} "
            "messages for it did not come back.\n\n"
            "The bonus lasts while the copy is in the chat: a deleted summary "
            "does not spread the bot. A summary is refunded once, so sending "
            "it again will not bring the refund back."
        ),
        "share.refund_soon": "Just checked — give the chat a minute.",
        "share.check_started": "Checking the chat…",
        "share.check_none": "This chat has no finished summary to check.",
        "run.publish_confirm": (
            "Publish the summary into its source chat «{title}»?"
        ),
        "run.publish_yes": "✅ Yes",
        "run.publish_no": "❌ No",
        # The screen before a post: instead of a second «Yes/No», the choice of
        # what the post will be. The owner's text lives in ONE post only.
        "run.publish_note_prompt": (
            "Add text for the header of the post in «{title}» — or publish as "
            "it is."
        ),
        "run.publish_note_with": "Add text",
        "run.publish_note_without": "Without text",
        "run.publish_note_wait": (
            "Send the header text for «{title}» in one message — and I will "
            "publish it."
        ),
        "run.publish_note_empty": (
            "An empty message cannot go into the header. Send the text or press "
            "«Cancel»."
        ),
        "run.publish_note_too_long": (
            "The text is longer than {limit} characters — the header will not "
            "fit a caption. Shorten it and send it again."
        ),
        # ── inline share: the same choice, but Telegram sends the message
        "run.share_pick": "Pick a chat",
        "run.share_pick_prompt": (
            "Pick a chat — the summary will go out from your own name, marked "
            "as sent via the bot."
        ),
        "run.share_note_ready": (
            "The text is attached. Pick a chat — it will go with the summary "
            "into «{title}»."
        ),
        # Immediate answer to «Yes»: a publication takes up to a minute, and
        # without this line the confirmation window looks unanswered.
        "run.publish_progress": (
            "⏳ Publishing into «{title}»… This takes up to a minute."
        ),
        "run.publish_busy": (
            "⏳ The publication is already under way — wait for it to finish, "
            "no need to send it a second time."
        ),
        "run.publish_duplicate": (
            "✅ This summary has already been published into «{title}» — there "
            "will be no second copy. To publish it again, run the summary once "
            "more."
        ),
        "run.publish_done": "✅ The summary is published into «{title}».",
        "run.publish_none": (
            "This summary has nothing to publish: the source chat would get "
            "an empty digest."
        ),
        "run.publish_too_short": (
            "Not sent to the chat: this summary is almost entirely the repeated "
            "signature, and anti-spam reads such posts as a mailing. The summary "
            "stays with you."
        ),
        "run.publish_unavailable": (
            "The reader account is unavailable — publishing is not possible now."
        ),
        # The state, not this press, decides: details and the reset button live
        # on the admin panel's «📣 Publications» screen.
        "run.publish_blocked": (
            "⛔ Publication into this chat is off for now: it refused us "
            "earlier (muted, banned, or deleting our posts). We will try "
            "again — at most once a day."
        ),
        "run.publish_paused": (
            "Publications from this account are paused: Telegram restricted it. "
            "See the admin panel, «📣 Publications»."
        ),
        # ── admin panel ───────────────────────────────────────────────────
        "admin.back": "⬅️ Admin panel",
        "admin.back_to_card": "⬅️ Back to card",
        "admin.plan_quota": "limit {used}/{limit} msgs (left {left})",
        "admin.users_title": "👥 <b>Users</b> ({shown} of {total}):",
        "admin.user_row": (
            "{crown}{name} · {plan} · summ {summaries} · ⭐ {stars}"
        ),
        "admin.page_prev": "◀️ Prev.",
        "admin.page_next": "Next ▶️",
        "admin.sort_button": "🔀 Sort: {sort}",
        "admin.sort_title": (
            "🔀 <b>Sort the list</b>\n\nPick a criterion — the list reopens "
            "from the first page."
        ),
        "admin.sort_activity": "by activity",
        "admin.sort_messages": "by messages spent",
        "admin.sort_stars": "by Stars paid",
        "admin.sort_summaries": "by summaries",
        "admin.sort_alpha": "by name",
        "admin.filter_button": "🎚 Filter ({count})",
        "admin.filter_title": (
            "🎚 <b>Filter users</b>\n\nEvery checked condition applies "
            "together. Matching now: {count}."
        ),
        "admin.filter_show": "Show ({count})",
        "admin.filter_reset": "♻️ Reset",
        "admin.filter_p": "who paid",
        "admin.filter_r": "with refunds",
        "admin.filter_s": "who ran summaries",
        "admin.filter_b": "blocked",
        "admin.filter_i": "no activity",
        "admin.add_user": "➕ Add a user (@username)",
        "admin.user_card": (
            "👤 <b>{name}</b> · <code>{uid}</code>\n"
            "Plan: {plan}{admin_note}\n"
            "Share refunds: {share_shares} "
            "({share_messages} messages back)\n"
            "Created: {created}\n\n"
            "Logins: {logins}\n"
            "Summaries: {summary_total} (today {summary_today})\n"
            "Tokens: {tokens} (prompt {prompt} / completion {completion}, "
            "errors {errors})\n"
            "First seen: {first_seen}\n"
            "Last seen: {last_seen}\n"
            "Journal events: {events} · last: <b>{last_kind}</b>\n\n"
            "<b>Chats:</b>\n{chats}\n\n"
            "🧭 <b>Screens</b>\n{nav}"
        ),
        # The screen trail of one user (see ui.nav_screen).
        "admin.nav_last": "Last press: <b>{screen}</b> · {ts}",
        "admin.nav_row": "• {screen} — {hits}× · from {first} to {last}",
        "admin.nav_row_once": "• {screen} — {hits}× · {first}",
        "admin.nav_more": "… and {more} more",
        "admin.nav_none": "No presses at all: /start and nothing else (or never came).",
        "admin.none": "—",
        "admin.role_admin": " · 👑 admin",
        "admin.no_handle": "no @",
        "admin.block": "⛔ Block",
        "admin.unblock": "✅ Unblock",
        "admin.search_button": "🔍 Search",
        "admin.search_prompt": "Who to find? Send the @username or the user id.",
        "admin.search_none": (
            "Nothing found for «{query}». Try another name or id."
        ),
        "admin.search_title": "Found for «{query}»: {count}. Pick one:",
        "admin.message_button": "✉️ Send a message",
        "admin.message_prompt": (
            "A message for <b>{name}</b> · <code>{uid}</code>.\n\n"
            "Send the text — it goes out from the bot in a DM. "
            "«Cancel» returns to the panel."
        ),
        "admin.message_text_only": "Text only: the bot does not forward photos or stickers.",
        "admin.message_sent": "The message was sent to {name}.",
        "admin.message_failed": (
            "Could not reach {name}: the reason and the full text are in «Guests»; "
            "you can pass it on by hand."
        ),
        "admin.delete": "🗑 Delete",
        "admin.delete_yes": "🗑 Yes, delete for good",
        "admin.delete_admin_refused": "An admin cannot be deleted: the record comes back from the config.",
        "admin.delete_confirm": (
            "Delete <b>{name}</b> · <code>{uid}</code>?\n\n"
            "Their chats, schedules, summary history, payments and journal "
            "will go too. This cannot be undone.\n\n"
            "«Block» is different: the record, limits and history stay, only "
            "the door closes."
        ),
        "admin.deleted": (
            "User {name} · {uid} deleted. Their next message will start the "
            "introduction from scratch."
        ),
        "admin.grant_button": "🎁 Grant access (messages)",
        "admin.payments_button": "💳 Payments",
        "admin.ulog_button": "📜 User journal",
        "admin.setplan": "User {uid} plan: {plan}.",
        "admin.chats_none": "• none",
        "admin.grant_menu": (
            "👤 <b>{name}</b> · <code>{uid}</code>\n"
            "Plan: {plan}\n\n"
            "Grant messages (sending a summary into its source chat returns "
            "part of what it charged, see «📤 Send the summary to a chat»):"
        ),
        "admin.grant_amount": "{mark}+{amount} messages",
        "admin.card_button": "👤 Card",
        "admin.adduser_prompt": (
            "Send the user's @username (e.g. <code>@durov</code>). "
            "The name is looked up through the admin reader account. "
            "«Cancel» — exit."
        ),
        "admin.adduser_bad": (
            "An @username is needed: 5–32 characters, letters/digits/_, "
            "starts with a letter. Try again or «Cancel»."
        ),
        "admin.reader_unavailable": "The admin reader account is unavailable.",
        "admin.adduser_failed": (
            "Could not find @{name}: {exc}. Try again or «Cancel»."
        ),
        "admin.adduser_done": (
            "👤 User <b>{username}</b> · <code>{uid}</code> created. "
            "Grant summary access:"
        ),
        "admin.grant_done": (
            "🎁 {amount} messages credited.\n"
            "Plan: {plan}"
        ),
        "admin.grant_custom_button": "✏️ Custom amount",
        "admin.grant_custom_prompt": (
            "How many messages to grant {name} (<code>{uid}</code>)?\n"
            "Send a whole number from 1 to {max}."
        ),
        "admin.grant_custom_bad": (
            "A whole number from 1 to {max} is needed. Send it again."
        ),
        "admin.grant_confirmed": (
            "✅ {amount} messages granted.\n"
            "Remaining: {left}.\n"
            "{notice}"
        ),
        "admin.grant_notice_yes": "The guest was notified.",
        "admin.grant_notice_no": (
            "The guest was NOT notified: the bot is blocked or unreachable."
        ),
        "admin.grant_toast": "✅ +{amount}",
        "admin.panel_title": (
            "📊 <b>Monitoring panel</b>\n\n"
            "<b>Today ({today} MSK):</b>\n"
            "• Logins: {starts}\n"
            "• Summaries: {summ_today}\n"
            "• Quota denials: {quota_denied}\n"
            "• Access denials: {access_denied}\n"
            "• Summary errors: {summary_error}\n"
            "• Tokens: {tok_today}\n\n"
            "<b>All time:</b>\n"
            "• Users: {users}\n"
            "• Opened the bot and pressed nothing: {idle}\n"
            "• Opened the bot and closed the connect screen («❌ Cancel»): {cancelled}\n"
            "• Summaries: {summ_all} (successful runs with tokens: {runs})\n"
            "• Tokens: {tok_all} (prompt {prompt} / completion {completion})\n"
            "• Provider errors: {errors}\n"
            "• Journal events: {events}{pruned}\n"
            "• ⭐ Earned: {stars_paid} · refunded: {stars_refunded} · bot "
            "balance: {stars_balance}\n\n"
            "👑 Model :: <b>admin:</b> <code>{admin_model}</code> "
            "({admin_provider}) · <b>guest:</b> <code>{guest_model}</code> "
            "({guest_provider})"
        ),
        "admin.panel_pruned": " (old pruned: {pruned} events, {nav} screens)",
        "admin.panel_users": "👥 Users",
        "admin.panel_journal": "📜 Journal",
        "admin.panel_pubs": "📣 Publications",
        "admin.panel_sched": "🗓 Publication schedule",
        # ── publications screen ───────────────────────────────────────────
        "admin.sched_title": "🗓 <b>Publication schedule</b>",
        "admin.sched_head": (
            "Campaign {campaign} · {count} chats in the campaign\n"
            "Checked every {tick} s, one post per pass."
        ),
        "admin.sched_rule": (
            "Each chat has its own interval: {lo}–{hi} h. A post goes out when "
            "the interval has passed AND {floor} new messages have accumulated "
            "(the same number is the size of the post; checked every 2 h)."
        ),
        "admin.sched_last": "Last post: {chat} — {when}.",
        "admin.sched_row": (
            "• {chat} — {when} · every {hours} h · posts {ok}, "
            "skipped {skip}"
        ),
        "admin.sched_row_skip": (
            "• {chat} — {when} · every {hours} h · posts {ok}, "
            "skipped {skip} ({note})"
        ),
        "admin.sched_more": "…and {more} more chats.",
        "admin.sched_blocked_title": "⛔ Not posting ({count}):",
        "admin.sched_blocked_row": "• {chat} — {reason}",
        "admin.sched_reason_removed": "the previous post was deleted in the chat",
        "admin.sched_reason_blocked": "the chat does not accept publications",
        "admin.sched_empty": (
            "🗓 <b>Publication schedule</b>\n\n"
            "No chats in rotation: nowhere to publish."
        ),
        "admin.sched_refresh": "🔄 Refresh",
        "admin.pubs_title": (
            "📣 <b>Publications into chats</b> — {day} MSK\n\n"
            "Attempts today: {attempts}\n"
            "• sent: {sent}\n"
            "• failed: {failed}{classes}\n"
            "• deleted after sending: {removed}\n"
            "Account: {account}"
        ),
        "admin.pubs_classes": " ({classes})",
        "admin.pubs_account_ok": "working",
        "admin.pubs_account_paused": "paused until {until} · {reason}",
        "admin.pubs_mine": "<b>My chats with publication on:</b>",
        "admin.pubs_row": "• {chat} — {state} · streak {streak} · {result}",
        "admin.pubs_result_ok": "sent ({route}) {ts}",
        "admin.pubs_result_failed": "failed {ts} · {cls}",
        "admin.pubs_result_removed": "deleted after sending {ts}",
        "admin.pubs_result_none": "no attempts yet",
        "admin.pubs_state_ok": "ok",
        "admin.pubs_state_blocked": "blocked",
        "admin.pubs_state_removing": "removing",
        "admin.pubs_reset": "♻️ {chat}",
        "admin.pubs_reset_done": "Publication flag cleared: {chat}.",
        "admin.pubs_empty": "No chat has publication enabled.",
        "admin.panel_model": "⚙️ Model & reasoning",
        "admin.panel_invites": "🎟 Invites",
        "admin.panel_csv_users": "💾 CSV: users",
        "admin.panel_csv_events": "💾 CSV: events",
        "admin.panel_alert_test": "🔔 Test alerts",
        "admin.outreach_paused": "⏸ Campaign paused: no joins and no posts.",
        "admin.outreach_resumed": "▶️ Campaign resumed.",
        # ── «Campaign settings»: the panel's submenu ──────────────────────
        "admin.panel_outreach_settings": "⚙️ Campaign settings",
        "admin.panel_outreach_state": "{label} · {state}",
        "admin.os_title": "⚙️ <b>Campaign settings</b>",
        "admin.os_hint": (
            "The values below apply at once: the campaign re-reads them before "
            "every pass, so no restart is needed. «Reset to file» drops your "
            "change and restores the default: BOT_CONFIG.txt for the intervals, "
            "the plan file for the ceiling.\n\n"
            "Now: <b>{state}</b>"),
        "admin.os_state_running": "the campaign is running",
        "admin.os_short_running": "▶️ running",
        "admin.os_state_paused": "the campaign is paused",
        "admin.os_short_paused": "⏸ paused",
        "admin.os_pause": "⏸ Stop the campaign",
        "admin.os_resume": "▶️ Start the campaign",
        "admin.os_back": "⬅️ Back to settings",
        "admin.os_edit": "✏️ Change",
        "admin.os_reset": "♻️ Reset to file",
        "admin.os_card": (
            "{name}\n\n{help}\n\n"
            "<b>Now:</b> {value} — {source}\n"
            "<b>Allowed:</b> {bounds}\n"
            "<b>From the file:</b> {file}"),
        "admin.os_row": "{name} — {value}",
        "admin.os_edge_min": "from {value}",
        "admin.os_edge_max": "up to {value}",
        "admin.os_source_panel": "your value",
        "admin.os_source_file": "from the file",
        "admin.os_unset": "not set",
        "admin.os_file_per_chat": "the plan file sets it per chat",
        "admin.os_manual": "🚪 Chats we could not enter",
        "admin.manual_title": "🚪 <b>Chats we could not enter</b> — {count}",
        "admin.manual_hint": (
            "Tap a name to open the chat in Telegram and join by hand. The "
            "reason is next to it: a captcha is passed in your own client, a "
            "request is decided by the chat's admins. The list is rebuilt on "
            "every campaign pass."),
        "admin.manual_empty": "Empty: we entered every chat of the plan.",
        "admin.manual_row": "• {title} — {reason}",
        "admin.manual_row_nolink": "• {title} — {reason} (no openable link)",
        "admin.manual_reason_verify": "captcha: pass it in your client",
        "admin.manual_reason_verify_timeout": (
            "the captcha (chat check) was never passed: pass it in your own "
            "client and the chat returns to work by itself"
        ),
        "admin.manual_reason_pending": "waiting for the chat's admins",
        "admin.manual_reason_failed": "the join failed, we will retry",
        "admin.manual_reason_blocked": "could not enter",
        "admin.manual_reason_gate": (
            "newcomers may not write: checked once a day, for up to two days"
        ),
        "admin.manual_reason_left": "you walked out — no publications there",
        "admin.manual_page": "Page {page} of {pages}",
        "admin.manual_note": (
            "Not shown: refused by the content probe — {rejected}, "
            "removed from the plan — {dropped}."),
        "admin.panel_guests": "👥 Guests could not enter",
        "admin.panel_guests_count": "👥 Guests could not enter — {count}",
        "admin.guests_title": (
            "👥 <b>Guests could not enter</b> — {count}"),
        "admin.guests_hint": (
            "Chats that were never connected: guests' own adds and connections "
            "from the panel's «chat for guests» — the list names who tried and "
            "when. Tap a name to open the chat. As soon as the join goes "
            "through, the line leaves this list."),
        "admin.guests_empty": "Empty: every chat added by hand was connected.",
        "admin.guests_row": "• {who} · {title} — {reason}",
        "admin.guests_row_nolink": (
            "• {who} · {title} — {reason} (no openable link)"),
        "admin.guests_reason_pending": "waiting for the chat's admins",
        "admin.guests_reason_failed": "the join failed",
        "admin.guests_reason_gave_up": "the request was never approved (48 h)",
        "admin.guests_why_unresolved": "the reader could not find the chat by id",
        "admin.guests_why_reader": "the reader account is unavailable",
        "admin.guests_why_not_found": "nobody holds that username",
        "admin.guests_why_invalid": "that username is invalid",
        "admin.guests_why_invite": "the invite link did not open",
        "admin.guests_who_id": "id {id}",
        "admin.guests_who_panel": "panel",
        "admin.guests_page": "Page {page} of {pages}",
        "admin.guests_note": "Connected chats are not shown — {joined} of them.",
        "guest_alert.join_failed": (
            "👥 A guest could not get into the chat \"{chat}\": {why}. "
            "Account: {account}"),
        "guest_alert.panel_join_failed": (
            "👥 The chat \"{chat}\" was not connected for guests: {why}. "
            "Account: {account}"),
        "guest.panel_approved": (
            "✅ The chat «{label}» is connected for guests."),
        "guest.panel_gave_up": (
            "⏳ The chat «{label}» was never connected for guests: the request "
            "was not approved within {hours} h. Try again later.\n"
            "The account that must be in the chat: {account}"
        ),
        "guest.panel_gave_up_unknown": (
            "⏳ The chat behind the panel's invite link was never connected for "
            "guests: the request was not approved within {hours} h. Try again "
            "later.\n"
            "The account that must be in the chat: {account}"
        ),
        "guest_alert.panel_dead_invite_wait": (
            "👥 The invite link from the panel's «chat for guests» {ref}{chat} "
            "stopped working while the request waited — the request is "
            "dropped. Account: {account}"),
        "guest_alert.dead_invite": (
            "👥 A guest sent the invite link {ref}, but it does not work — the "
            "chat cannot be connected. Account: {account}"),
        "guest_alert.dead_invite_wait": (
            "👥 A guest was waiting for approval with {ref}{chat}, but the link "
            "stopped working — the request is dropped. Account: {account}"),
        "admin.os_bounds": "{low} to {high}",
        "admin.os_bounds_messages": "{min} to {max} messages",
        "admin.os_prompt": (
            "Setting «{name}» (now: {value}).\n"
            "Allowed: {bounds}.\n\n"
            "{hint}\n"
            "«❌ Cancel» — exit."),
        "admin.os_hint_seconds": (
            "Type a number of seconds — or add a unit: «5 min», «2 h»."),
        "admin.os_hint_messages": "Type a whole number of messages.",
        "admin.os_saved": "Saved: {name} — {value}.",
        "admin.os_bad": "❌ Not a number, or out of range.\n{hint}",
        "admin.os_order": (
            "❌ Not saved: {value} ({side}).\n"
            "The other end: «{other_name}» = {other_value}.\n"
            "The minimum cannot exceed the maximum."),
        "admin.os_side_min": "minimum",
        "admin.os_side_max": "maximum",
        "admin.os_reset_done": "Reset to the file value: {name} — {value}.",
        "admin.os_reset_none": "This setting has no value in the file.",
        "admin.os_stale": "Unknown setting — reopen the menu.",
        "admin.os_fmt_sec": "{value} s",
        "admin.os_fmt_min": "{value} min",
        "admin.os_fmt_min_sec": "{minutes} min {seconds} s",
        "admin.os_fmt_hour": "{value} h",
        "admin.os_fmt_hm": "{hours} h {minutes:02d} min",
        "admin.os_fmt_msgs": "{value} msgs",
        "admin.os_outreach_join_min_sec_name": "Pause between joins",
        "admin.os_outreach_join_min_sec_help": (
            "The least time to wait before the next join. The pause is drawn "
            "randomly from the range: an even rhythm gives a robot away, and the "
            "joins come from the same account that posts."),
        "admin.os_outreach_join_max_sec_name": "Pause between joins",
        "admin.os_outreach_join_max_sec_help": (
            "The upper end of the same pause. The average is about "
            "(minimum + maximum) / 2: at 90–900 s it is ~8 minutes, i.e. some "
            "100 joins in 13 hours — the account's daily limit."),
        "admin.os_outreach_first_post_min_sec_name": "First post in a chat",
        "admin.os_outreach_first_post_min_sec_help": (
            "The least time to wait after the write permission is confirmed "
            "(join plus check) before the first digest in that chat. Zero would "
            "mean «a post a second after joining» — a spam signal by itself, and "
            "the window also gives the digest something to read."),
        "admin.os_outreach_first_post_max_sec_name": "First post in a chat",
        "admin.os_outreach_first_post_max_sec_help": (
            "The upper end of the wait before the first post. Together with the "
            "minimum it sets the showcase window of the first digest: 2–6 hours "
            "by default."),
        "admin.os_outreach_plan_max_messages_name": "Publishing interval",
        "admin.os_outreach_plan_max_messages_help": (
            "How many NEW messages since the previous post make the next one go "
            "out — and how many of them the digest covers (one number).\n"
            "The first post of a chat also covers 200. It is checked every 2 "
            "hours.\n«Back to the file» resets it to 200."),
        "admin.alert_test_done": (
            "🔔 The test is sent. No message? Check the channel and the bot's "
            "rights (service log: alert to &lt;chat&gt; failed)."
        ),
        "admin.alert_test_failed": (
            "⚠️ The test did not go out. Check the service log: usually the bot "
            "was not added to the channel as an admin."
        ),
        "admin.csv_users": "👥 Users as of {day} MSK",
        "admin.csv_events": "📜 Event journal ({count} entries)",
        # ── admin: payments list & refund ─────────────────────────────────
        "admin.pay_title": (
            "💳 <b>Payments</b> · <code>{uid}</code>\n"
            "Stars paid: {paid} · refunded: {refunded}\n\n"
            "{list}\n\n"
            "<i>The refund is done by Telegram (refundStarPayment); the "
            "messages credited by the purchase are revoked, but not below what "
            "was already used.</i>"
        ),
        "admin.pay_row": "{n}. {ts} · {stars} ⭐ · {messages} msgs · {status}",
        "admin.pay_refund_row": "↩️ Refund #{n} · {stars} ⭐",
        "admin.pay_empty": "No purchases",
        "admin.pay_missing": "Payment not found or already refunded.",
        "admin.refund_failed": (
            "❌ Telegram rejected the refund (details in the service log)."
        ),
        "admin.refund_done": "↩️ Refunded {stars} ⭐ (payment {pid}).",
        "admin.refund_notice": (
            "↩️ Refund of {stars} ⭐ done. The messages credited by this "
            "purchase are revoked.\nRemaining: {left}."
        ),
        # ── admin: journal ────────────────────────────────────────────────
        "journal.header": "📜 <b>{title}</b> (total {total})",
        "journal.events": "Event journal",
        "journal.user": "Journal {uid}",
        "journal.empty": "empty",
        # ── admin: invites ────────────────────────────────────────────────
        "admin.inv_new": "➕ Create a code",
        "admin.inv_row": "🎟 {code} · {used}{exp}",
        "admin.inv_expires": ", until {ts}",
        "admin.inv_delete": "🗑",
        "admin.inv_title": (
            "🎟 <b>Invites</b> ({count}):\n"
            "The code next to the word — to send to the invitee; "
            "🗑 revokes it."
        ),
        "admin.inv_created": "New code (1 use, 7 days):\n{link}",
        "admin.inv_revoked": "The code is revoked.",
        "admin.inv_missing": "Code not found.",
        # ── admin: connect a chat for the shared guest reader ─────────────
        "admin.panel_guestchat": "👥 Chat for guests",
        "admin.guestchat_prompt": (
            "👥 <b>Chat for guests</b>\n\n"
            "Guests read with one shared guest account. A private chat (no "
            "public @username) cannot be connected by a guest himself. Send an "
            "invite link to such a chat — I will bring the guest account in "
            "once, and after that any guest adds this chat with a button and "
            "no errors.\n\n"
            "A public chat's @username works too: the guest account then joins "
            "by name."
        ),
        "admin.guestchat_joined": (
            "✅ The guest account is in «{label}». Any guest can now add this "
            "chat with the «➕ Add chat» button."
        ),
        "admin.guestchat_pending": (
            "⏳ A join request for «{label}» was sent from the guest account. "
            "The chat works once the chat administrator approves it."
        ),
        "admin.guestchat_failed": (
            "⚠️ Could not bring the guest account into «{label}»: {detail}. "
            "The chat is not connected for guests."
        ),
        "admin.guestchat_pending_link": (
            "⏳ A join request was sent from the guest account. The chat works "
            "once the chat administrator approves it."
        ),
        "admin.guestchat_failed_link": (
            "⚠️ Could not bring the guest account into the chat: {detail}. The "
            "chat is not connected for guests — check the link or send another "
            "one."
        ),
        # ── admin: model slots & reasoning ────────────────────────────────
        "models.title": "⚙️ <b>Models (two slots)</b>",
        "models.slot": (
            "<b>{name}</b>: <code>{model}</code> ({provider}) · {src} · "
            "reasoning {reasoning}"
        ),
        "models.src_none": "not set → active globals",
        "models.src_slot": "slot (MODEL_CONFIG.txt)",
        "models.none": "not set",
        "models.note": (
            "<i>Provider parameters (temperature / reasoning / chunk) are "
            "shared: temperature and reasoning are read from the slot's "
            "actual provider.</i>"
        ),
        "models.admin_button": "👑 Admin model",
        "models.guest_button": "👥 Guest model",
        "models.reason_button": "🧠 Provider reasoning",
        "models.pick": "🤖 Model for «{role}»:",
        "models.role_admin": "the admin",
        "models.role_guest": "the guests",
        "models.out_of_range": "The number is out of range.",
        "models.write_failed": "❌ Could not write the model slot.",
        "models.reason_title": (
            "🧠 Reasoning for <code>{provider}</code> "
            "(admin slot: {model}):"
        ),
        "models.bad_value": "Invalid value.",
        "models.reason_failed": "❌ Could not save reasoning.",
        "models.reason_saved": (
            "✅ Reasoning ({provider}): {before} → <b>{effort}</b>\n"
            "Model: <code>{model}</code> · {display}"
        ),
        "models.reason_none": "not set",
        "models.reserve_button": "🚑 Reserve model",
        "models.reserve_line": (
            "<b>Reserve</b> (shared by the admin and the guests): "
            "{model} ({provider})"
        ),
        "models.reserve_unset": (
            "<b>Reserve</b>: not set — with dry keys a summary does not go out"
        ),
        "models.reserve_pick": (
            "🚑 Where a summary goes when the main provider has no keys left:"
        ),
        "models.reserve_off": "Turn the reserve off",
        "models.reserve_cleared": "The reserve is off.",
        "models.reserve_clear_failed": "❌ Could not turn the reserve off.",
        # ── admin alerts (service/alerts.py) ──────────────────────────────
        "alert.who": "👤 {user}",
        "alert.kind_truncation": "Summary capped by the quota",
        "alert.kind_publish_failed": "The source-chat copy did not go out",
        "alert.kind_publish_unavailable": (
            "Cannot publish: the reader account is unavailable"
        ),
        "alert.kind_llm_auth": "The model rejected the key",
        "alert.kind_llm_quota": "The model quota is exhausted",
        "alert.kind_llm_transient": "The model side failed",
        "alert.kind_llm_other": "Model error",
        "alert.kind_llm_reserve": "The reserve model is in use",
        "alert.body_llm_reserve": (
            "Provider: {provider} · model: {model}. The reserve is in use "
            "because {from_provider} has no live keys left."
        ),
        "alert.kind_crash": "The summary core crashed",
        "alert.kind_startup": "No working model key",
        "alert.body_truncation": (
            "Analysed {kept} of {requested} messages "
            "(period {period}, {origin}). Left in the budget: {left}."
        ),
        "alert.body_publish": "Chat: {chat}. Reason: {reason}.",
        "alert.body_publish_unavailable": (
            "Chat: {chat}. Reader account: {reader} — unavailable."
        ),
        "alert.kind_publish_forbidden": "The chat does not accept our posts",
        "alert.kind_publish_account": (
            "The account is restricted by Telegram: publishing stopped"
        ),
        "alert.kind_publish_removed": "The chat removes published summaries",
        "alert.body_publish_forbidden": (
            "👤 {reader}\nClass: {class}.\nReason: {reason}"
        ),
        "alert.body_publish_account": (
            "Account: {reader}. Class: {class}. All publications are paused "
            "until {until}."
        ),
        "alert.body_publish_removed": (
            "Chat: {chat}. The post was deleted after it went out "
            "(in a row: {streak}) — publishing into this chat is stopped."
        ),
        "alert.kind_join_failed": "The guest account could not join a chat",
        "alert.body_join_failed": (
            "Chat: {chat}. Reader account: {reader}. Added by: {by}. "
            "Reason: {reason}."
        ),
        "alert.kind_join_account": "The account is restricted by Telegram: joins stopped",
        "alert.body_join_account": (
            "Reader account: {reader}. Telegram restricted it after spam reports: "
            "it cannot write to strangers or join public groups. Joins are paused "
            "until {until}; check and lift it at @SpamBot."
        ),
        "alert.kind_guest_joined": "A guest connected a chat",
        "alert.body_guest_joined": (
            "{who} connected «{chat}» — account {reader}."
        ),
        "alert.kind_guest_pending": "Guest: a join request",
        "alert.body_guest_pending": (
            "{who}: a request to join «{chat}» is waiting for approval — "
            "account {reader}."
        ),
        "alert.body_llm": "Provider: {provider} · model: {model}.",
        "alert.body_crash": "Chat: {chat} · period: {period}.",
        "alert.body_startup": "Slots without a key: {slots}.",
        "alert.kind_backup_push_failed": "The state copy did not reach GitHub",
        "alert.body_backup_push_failed": (
            "Reason: {reason}. The commit stays on the server and goes "
            "out on the next successful attempt."
        ),
        "alert.kind_signup": "New user",
        "alert.body_signup": (
            "Registered. Signup budget: {budget} messages."
        ),
        "alert.kind_payment": "Stars payment",
        "alert.body_payment": (
            "{messages} messages credited for {stars} ⭐. Budget: {budget}."
        ),
        "alert.kind_payment_issue": "⚠️ Stars payment: not credited",
        "alert.body_payment_issue": (
            "Reason: {reason}. Stars: {stars}, messages: {messages}. "
            "Payment: {charge}."
        ),
        "alert.reason_payload": "the payment does not match the catalog",
        "alert.reason_blocked_refunded": (
            "the account is blocked, the Stars were refunded automatically"
        ),
        "alert.reason_blocked_refund_failed": (
            "the account is blocked and the auto-refund failed — refund by hand"
        ),
        "alert.reason_refund_seen": (
            "a refund is in the Telegram ledger that the panel never issued"
        ),
        "alert.reason_ledger_unmatched": (
            "the charge is in the Telegram ledger but does not match the catalog"
        ),
        "alert.reason_ledger_truncated": (
            "the Telegram ledger is too long — the pass did not reach the "
            "newest operations"
        ),
        "alert.reason_ledger_error": "the Telegram Stars ledger is unreachable",
        "alert.kind_test": "Alert delivery test",
        "alert.body_test": (
            "Delivery test: if this message arrived, the alerts are set up "
            "correctly."
        ),
        "alert.origin_ui": "run by hand",
        "alert.origin_schedule": "scheduled",
        "alert.suppressed": (
            "…and {count} more like this in the last {minutes} min"
        ),
        "alert.diag_header": "🧾 Diagnostics",
        "alert.file_caption": "🧾 Diagnostics: {title}",
        # ── RAG over the chat archive (admin-only first) ───────────────────
        "menu.rag": "🔎 Ask the archive",
        "rag.ask_title": "🔎 Ask the chat archive",
        "rag.ask_prompt": (
            "Send one question in a single message. The answer will use only "
            "the indexed messages of this chat. The bot remembers the last "
            "questions of this chat for a limited time to understand "
            "follow-ups; the answer still relies only on fresh sources. A "
            "successful answer is billed for the evidence messages passed to "
            "the model."
        ),
        "rag.no_index": (
            "No indexed chats yet. The archive appears after the chat's first "
            "summary."
        ),
        "rag.chat_not_indexed": (
            "This chat's archive is not ready yet. It will be created "
            "automatically after the next summary."
        ),
        "rag.not_allowed": "Archive search is not available yet.",
        "rag.question_too_long": "The question is too long: at most {limit} characters.",
        "rag.searching": "🔎 Searching the archive…",
        "rag.refusal": "There is not enough data in the archive to answer this question.",
        "rag.busy": "The previous archive question is still running — wait for its answer.",
        "rag.quota_needed": (
            "Not enough messages: this answer needs {required}, {left} left."
        ),
        "rag.billed": "Billed messages: {count}",
        "rag.sources": "Quotes",
        "rag.coverage": (
            "Indexed from {sent_from} to {sent_to}, {count} messages; this is "
            "not the whole chat history."
        ),
        "rag.coverage_empty": (
            "No indexed messages; this is not the whole chat history."
        ),
        "rag.error": "Search failed: {reason}",
        "rag.index_button": "♻️ Rebuild archive",
        "rag.index_title": "🔎 Chat archive search",
        "rag.index_not_indexed": "This chat is not indexed yet.",
        "rag.index_ready": (
            "Ready: {messages} messages, {chunks} chunks, "
            "from {sent_from} to {sent_to}."
        ),
        "rag.index_needs_reindex": (
            "The index is stale (model or chunker version changed) — reindex "
            "is needed."
        ),
        "rag.indexing": "Indexing is running…",
        "rag.index_failed": "The last indexing run failed: {error}",
        "rag.index_disclosure": (
            "The archive is maintained automatically after every chat "
            "summary. Indexing runs locally on the server (ONNX embeddings); "
            "raw texts stay in the local database and are pruned after the "
            "retention period. When a question is asked, the question, "
            "retrieved fragments and a bounded number of recent dialog turns "
            "for this chat are sent to the chat-model provider. A "
            "successful question spends the evidence messages passed to the "
            "model from the shared message balance."
        ),
        "rag.index_start": "♻️ Index",
        "rag.index_reindex": "♻️ Rebuild",
        "rag.index_delete": "🗑 Delete index",
        "rag.index_delete_confirm": (
            "Delete the index and stored messages of this chat?"
        ),
        "rag.index_deleted": "Index deleted.",
        "rag.index_done": "Indexing finished: {messages} messages, {chunks} chunks.",
        "rag.index_busy": "Indexing for this chat or reader account is already running.",
        "rag.index_no_embedder": (
            "The local embedding model is unavailable; check the model "
            "directory and the log."
        ),
        "rag.index_progress": (
            "Indexing: batch {done} of {total}, {messages} messages, "
            "{chunks} chunks…"
        ),
        "rag.index_progress_collect": (
            "Indexing: {messages} messages collected, {pages} pages…"
        ),
        "rag.index_truncated": (
            "Part of the history was not indexed: the limit {reason} was hit."
        ),
        "rag.index_cap_note": (
            "The index was trimmed by the per-chat chunk cap: some older "
            "messages were not included."
        ),
        "rag.back": "⬅️ Back",
    },
}
