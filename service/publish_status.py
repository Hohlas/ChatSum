"""Statuses of a source-chat publication (from `service.runner`).

The caller words the notice; keeping the vocabulary here lets the publication
health module and the runner share one source without a circular import.
`service.runner` re-exports them, so `runner.PUBLISH_*` keeps working.
"""

PUBLISHED = "published"
PUBLISH_FORBIDDEN = "forbidden"
PUBLISH_FAILED = "failed"
PUBLISH_UNAVAILABLE = "unavailable"
PUBLISH_EMPTY = "empty"
PUBLISH_BUSY = "busy"
PUBLISH_DUPLICATE = "duplicate"
PUBLISH_BLOCKED = "blocked"
PUBLISH_PAUSED = "paused"
PUBLISH_TOO_SHORT = "too_short"

# Floor for the published text, in bytes of what actually goes into the chat
# (see the long note in the git history: it stops a post that IS the shared tail,
# which anti-spam reads as a template mailing).
MIN_PUBLISH_TEXT_BYTES = 2048
