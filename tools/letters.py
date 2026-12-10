#!/usr/bin/env python3
"""The negotiation ledger and the letter queue, from the command line.

Why a tool and not a bot screen: the owner cannot read the campaign account's
private messages (one live session per account, and it lives in the service),
so the service carries the answers into the ops channel. The queue has the same
shape — an agent or the owner puts a text in, the service sends it from the
campaign account at a human pace (`service/letters.py`). This tool is the
writing end; it needs no Telegram token at all, only the service DB.

    # whom to write next, best fit first
    ./venv/bin/python tools/letters.py candidates

    # queue a letter (the text is the owner's; keep it personal)
    ./venv/bin/python tools/letters.py add --to @example_saver --chat @example_chat_odn \
        --file /tmp/opencode/letter-example_saver.md

    # where the negotiation stands
    ./venv/bin/python tools/letters.py list
    ./venv/bin/python tools/letters.py status --to @Example_zicke --set referred \
        --referred-to @Example_igorek --note "владелец чата, ответа пока нет"

Everything is idempotent: `add` for a person who already has an open letter is
refused instead of sending a second cold message, and `seed` only fills empty
fields of the cards the campaign already knows.
"""

import argparse
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from service import letters  # noqa: E402
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402

STATUS_LABELS = {
    "new": "новый",
    "sent": "ждём ответа",
    "replied": "ответил",
    "referred": "перенаправил",
    "refused": "отказал",
    "avoid": "не писать (наша оценка)",
    "silent": "молчит",
    "blocked": "не написать",
    "wrong": "не тот адресат",
}


def _body(args) -> str:
    text = args.text or ""
    if args.file:
        with open(args.file, encoding="utf-8") as handle:
            text = handle.read()
    return text.strip()


async def cmd_add(db, cfg, args) -> int:
    body = _body(args)
    if not body:
        print("❌ пустой текст: нужен --file или --text")
        return 2
    if args.chat:
        for target in await db.list_outreach_targets(
                owner_id=cfg.outreach_owner_id):
            if str(target["ref"] or "").lower() != args.chat.strip().lower():
                continue
            if (target["consent"] or "") == "refused":
                print(f"❌ {target['ref']}: админ отказал — письма не будет")
                return 1
        # The freeze (21.11.2026): a cold first-touch letter into a chat that
        # already publishes fine is not written at all. Publishing never needed
        # consent, so the ask opened nothing — while it forced a decision the
        # admin would otherwise never make, and that ask is what gets reported.
        if not args.deal and await letters.publishes_fine(
                db, cfg, str(args.chat).strip().lower()):
            print(f"⏸ {args.chat}: сводки там и так выходят — холодное письмо "
                  f"заморожено.\n"
                  f"   Разрешение там не нужно, а просьба — лишний повод для "
                  f"жалобы.\n"
                  f"   Предложение размещения или партнёрства: добавьте --deal.")
            return 1
    contact_id = await db.upsert_outreach_contact(
        cfg.outreach_owner_id, args.to, chat_ref=args.chat, title=args.title,
        role=args.role, note=args.note)
    card = await db.get_outreach_contact(contact_id)
    if card["status"] not in ("new", "silent"):
        print(f"⚠️ {card['username']} уже в состоянии "
              f"«{STATUS_LABELS.get(card['status'], card['status'])}»: "
              f"второе холодное письмо не ставится. "
              f"Сменить состояние: status --to {card['username']} --set ...")
        return 1
    status = "queued" if args.send else "draft"
    purpose = "deal" if args.deal else "return"
    letter_id = await db.queue_letter(
        cfg.outreach_owner_id, contact_id, body, args.account,
        status=status, purpose=purpose)
    if status == "draft":
        print(f"📝 черновик #{letter_id} для {card['username']} "
              f"({len(body)} символов, чат {card['chat_ref'] or '—'}, "
              f"повод: {'размещение' if purpose == 'deal' else 'вернуть чат'}). "
              f"Сервис пришлёт его владельцу на проверку; отправится только "
              f"после «✅ Отправить».")
    else:
        print(f"✅ письмо #{letter_id} для {card['username']} в очереди "
              f"({len(body)} символов, чат {card['chat_ref'] or '—'})")
    return 0


async def cmd_list(db, cfg, args) -> int:
    statuses = tuple(args.status) if args.status else None
    rows = await db.list_outreach_contacts(statuses=statuses,
                                           owner_id=cfg.outreach_owner_id)
    if not rows:
        print("пусто")
        return 0
    print(f"{'кому':<22} {'статус':<15} {'чат':<28} роль      заметка")
    for row in rows:
        print(f"{row['username']:<22} "
              f"{STATUS_LABELS.get(row['status'], row['status']):<15} "
              f"{(row['chat_ref'] or '—'):<28} {row['role']:<9} "
              f"{row['note'] or ''}")
    return 0


async def cmd_candidates(db, cfg, args) -> int:
    rows = await letters.candidates(cfg, db, limit=args.limit,
                                    purpose=args.purpose)
    if not rows:
        if args.purpose == "return":
            print("писать некому: нет чатов, где публикации не выходят "
                  "и известен админ.\n"
                  "В чаты, где сводки и так выходят, холодные письма "
                  "заморожены: разрешение там не нужно, а просьба — повод "
                  "для жалобы. Предложение размещения — candidates --purpose deal.")
        else:
            print("писать некому: нет чатов с известным админом и хорошим баллом")
        return 0
    for row in rows:
        score = row["fit_score"] if row["fit_score"] is not None else "-"
        print(f"{str(score):>2}  {row['to']:<24} "
              f"{row['ref']:<28} {row['title'] or ''}")
    return 0


async def cmd_status(db, cfg, args) -> int:
    card = await db.find_outreach_contact(cfg.outreach_owner_id, args.to,
                                          args.chat)
    if card is None:
        if not args.create:
            print(f"❌ карточки {args.to} для чата {args.chat or '—'} нет "
                  f"(создать: --create --role ... --title ...)")
            return 1
        # A person met outside the plan (a referral, a mistaken address) has to
        # be recordable without inventing a letter for him.
        contact_id = await db.upsert_outreach_contact(
            cfg.outreach_owner_id, args.to, chat_ref=args.chat,
            title=args.title, role=args.role, status=args.set,
            note=args.note, referred_to=args.referred_to)
        card = await db.get_outreach_contact(contact_id)
    await db.set_contact_status(card["id"], args.set, note=args.note,
                                referred_to=args.referred_to)
    saved = await db.get_outreach_contact(card["id"])
    print(f"✅ {saved['username']}: "
          f"{STATUS_LABELS.get(saved['status'], saved['status'])}"
          + (f" → {saved['referred_to']}" if saved["referred_to"] else ""))
    return 0


async def cmd_queue(db, cfg, args) -> int:
    rows = await db.list_letters(statuses=("draft", "queued", "failed"),
                                 limit=50)
    if not rows:
        print("очередь писем пуста")
        return 0
    states = {"draft": "черновик", "queued": "в очереди", "failed": "провал"}
    for row in rows:
        state = states.get(row["status"], row["status"])
        print(f"#{row['id']:<4} {row['to_username']:<22} "
              f"{(row['to_chat_ref'] or '—'):<28} {state:<10} "
              f"{row['attempts']} попыток {row['error'] or ''}")
    return 0


async def cmd_unblock(db, cfg, args) -> int:
    """Lifts the delivery-health block of a chat (the bot's own button does this)."""
    wanted = args.chat.strip().lower()
    for target in await db.list_outreach_targets(owner_id=cfg.outreach_owner_id):
        if str(target["ref"] or "").lower() != wanted:
            continue
        chat_id = target["chat_id"]
        if chat_id is None:
            print(f"❌ у {target['ref']} ещё нет chat_id")
            return 1
        await db.reset_publish_state(cfg.outreach_owner_id, int(chat_id))
        print(f"✅ блокировка публикаций снята: {target['ref']}")
        return 0
    print(f"❌ чата {args.chat} нет в плане кампании")
    return 1


async def cmd_cancel(db, cfg, args) -> int:
    """Takes a queued letter out of the queue (it stays in the log)."""
    rows = await db.list_letters(statuses=("draft", "queued"), limit=200)
    target = next((row for row in rows if row["id"] == args.id), None)
    if target is None:
        print(f"❌ письма #{args.id} в очереди нет")
        return 1
    await db.set_letter_result(args.id, "cancelled",
                               error=args.reason or "отменено")
    print(f"✅ письмо #{args.id} ({target['to_username']}) отменено")
    return 0


async def cmd_consent(db, cfg, args) -> int:
    """Records the admin's answer on the chat itself (`outreach_targets`)."""
    wanted = args.chat.strip().lower()
    for target in await db.list_outreach_targets(owner_id=cfg.outreach_owner_id):
        if str(target["ref"] or "").lower() == wanted:
            await db.set_outreach_consent(target["id"], args.set,
                                          invite_link=args.invite or None)
            print(f"✅ {target['ref']}: согласие «{args.set}»"
                  + (f", ссылка сохранена" if args.invite else ""))
            return 0
    print(f"❌ чата {args.chat} нет в плане кампании")
    return 1


async def cmd_seed(db, cfg, args) -> int:
    count = await letters.seed_contacts(cfg, db)
    print(f"✅ карточек сверено: {count}")
    return 0


async def cmd_pause(db, cfg, args) -> int:
    await letters.pause_for(db, args.hours * 3600, "вручную")
    print(f"⏸ письма на паузе {args.hours} ч")
    return 0


async def cmd_resume(db, cfg, args) -> int:
    await letters.resume(db)
    print("▶️ пауза снята")
    return 0


async def run(args) -> int:
    cfg = Config.from_env()
    db = Database(cfg.db_path)
    await db.connect()
    try:
        return await {
            "add": cmd_add,
            "list": cmd_list,
            "candidates": cmd_candidates,
            "status": cmd_status,
            "queue": cmd_queue,
            "seed": cmd_seed,
            "consent": cmd_consent,
            "cancel": cmd_cancel,
            "unblock": cmd_unblock,
            "pause": cmd_pause,
            "resume": cmd_resume,
        }[args.command](db, cfg, args)
    finally:
        await db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Переговоры с админами чатов: карточки, очередь писем")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="поставить письмо в очередь")
    add.add_argument("--to", required=True, help="@username получателя")
    add.add_argument("--chat", default="", help="@chatref, о котором речь")
    add.add_argument("--role", default="admin",
                     choices=("admin", "owner", "ads", "other"))
    add.add_argument("--title", default="", help="имя человека, для отчёта")
    add.add_argument("--note", default="", help="заметка")
    add.add_argument("--text", default="", help="текст письма")
    add.add_argument("--file", default="", help="файл с текстом (UTF-8)")
    add.add_argument("--account", default="guest",
                     help="какой читатель отправляет (guest = рассылочный)")
    add.add_argument("--send", action="store_true",
                     help="сразу в очередь, без проверки владельцем")
    add.add_argument("--deal", action="store_true",
                     help="письмо-предложение размещения или партнёрства; "
                          "только оно может уйти в чат, где сводки и так выходят")

    listing = sub.add_parser("list", help="карточки людей")
    listing.add_argument("--status", nargs="*", default=None,
                         choices=("new", "sent", "replied", "referred",
                                  "refused", "avoid", "silent", "blocked",
                                  "wrong"))

    cand = sub.add_parser("candidates", help="кому писать дальше")
    cand.add_argument("-n", "--limit", type=int, default=5)
    cand.add_argument("--purpose", default="return",
                      choices=("return", "deal"),
                      help="return — чаты, где публикации не выходят (вернуть); "
                           "deal — куда можно предложить размещение")

    status = sub.add_parser("status", help="сменить состояние переговоров")
    status.add_argument("--to", required=True)
    status.add_argument("--chat", default="")
    status.add_argument("--set", required=True,
                        choices=("new", "sent", "replied", "referred",
                                 "refused", "avoid", "silent", "blocked",
                                 "wrong"))
    status.add_argument("--note", default="")
    status.add_argument("--referred-to", default="")
    status.add_argument("--create", action="store_true",
                        help="завести карточку, если её ещё нет")
    status.add_argument("--role", default="admin",
                        choices=("admin", "owner", "ads", "other"))
    status.add_argument("--title", default="", help="имя человека")

    sub.add_parser("queue", help="очередь и провалы")
    sub.add_parser("seed", help="завести карточки из admin_contact целей")

    unblock = sub.add_parser("unblock", help="снять блокировку публикаций чата")
    unblock.add_argument("--chat", required=True)

    cancel = sub.add_parser("cancel", help="снять письмо с очереди")
    cancel.add_argument("--id", type=int, required=True)
    cancel.add_argument("--reason", default="")

    consent = sub.add_parser("consent", help="ответ админа на уровне чата")
    consent.add_argument("--chat", required=True)
    consent.add_argument("--set", required=True,
                         choices=("", "asked", "granted", "refused"))
    consent.add_argument("--invite", default="", help="ссылка-приглашение")

    pause = sub.add_parser("pause", help="остановить отправку")
    pause.add_argument("--hours", type=float, default=24.0)
    sub.add_parser("resume", help="снять паузу")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
