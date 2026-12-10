"""ChatSum Bot Service (stage 2: two readers, multi-user).

One aiogram bot (Bot API, DM only) serves the admin and many guests. Two
Telethon reader accounts (admin / guest) join and read public chats; the
requester's role selects the reader and the model slot. The analysis core
lives in main.py, imperative seams: `publisher` (delivery), `client`
(reader), `excluded/priority_users` (per-user filters), `role` (model slot).
"""
