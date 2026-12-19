"""One shared validator for the bot and panel, including upgrades from versions without a limit."""
def read() -> int:
    import config
    limit = getattr(config, "BOT_HOLIDAY_ATTEMPTS", 1)
    return limit if type(limit) is int and 1 <= limit <= 9 else 1
