"""Message collection/optimization and Telegram send wrappers (step 4d).

Each helper takes the application object (`self`, a ChatSumBot) as its first
argument; the wrappers supply the current Telegram client / destination.
Nothing here imports main.py.
"""
from chatsum import messages as messages_core
from chatsum import publish as publish_mod


def optimize_messages(self, messages_data, chat_id_str):
    """Wrapper: keep the old signature, supply current user lists."""
    return messages_core.optimize_messages(
        messages_data, chat_id_str, self.EXCLUDED_USERS, self.PRIORITY_USERS)


async def collect_messages(self, chat_id, hours=None, days=None, limit=None,
                           range_start=None, range_end=None,
                           time_range_start=None, time_range_end=None):
    """Wrapper: keep the old signature, supply the current TG client."""
    return await messages_core.collect_messages(
        self.telegram_client, chat_id, hours=hours, days=days, limit=limit,
        range_start=range_start, range_end=range_end,
        time_range_start=time_range_start,
        time_range_end=time_range_end)


async def send_summary_message(self, text, topic_id, post_to_source=False, source_chat_id=None):
    """Wrapper: supply the current client + destination (bound as method)."""
    return await publish_mod.send_summary_message(
        self.telegram_client, text, topic_id, post_to_source, source_chat_id,
        self.RESULTS_DESTINATION)


async def _send_telegram_summary_parts(self, chat_name, chat_id, topic_id, parts, bot_footer, post_to_source):
    """Wrapper: keep the old signature, supply client + destination."""
    return await publish_mod._send_telegram_summary_parts(
        self.telegram_client, self.RESULTS_DESTINATION, chat_name, chat_id, topic_id,
        parts, bot_footer, post_to_source)


async def _send_telegram_single(self, chat_name, chat_id, topic_id, full_content, post_to_source):
    """Wrapper: keep the old signature, supply client + destination."""
    return await publish_mod._send_telegram_single(
        self.telegram_client, self.RESULTS_DESTINATION, chat_name, chat_id, topic_id,
        full_content, post_to_source)

