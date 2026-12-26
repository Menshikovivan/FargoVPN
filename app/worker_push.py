"""Synchronous best-effort notifications for short-lived workers."""


def worker_notifier(source: str):
    def push_result(event, detail=""):
        try:
            from push_service import publish_event
            publish_event(event, detail)
        except Exception:
            # A missing optional sender must not change the job outcome.
            import logging
            logging.getLogger(source).warning("Push unavailable for %s", event)

    return push_result
