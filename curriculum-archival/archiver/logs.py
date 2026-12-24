"""JSON logs to stderr and a separate security log. Known credentials are removed from every line."""
import datetime
import json
import logging
import logging.handlers
import os
import re

log = logging.getLogger("archiver")
_security = logging.getLogger("archiver.security")


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Redactor:
    PATTERNS = [re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
                re.compile(r"(?i)((?:authorization|x-api-key|x-subscription-token|api[_-]?key)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s\"',}]+")]

    def __init__(self):
        self.values = set()

    def add(self, value):
        if len(value) >= 8:  # shorter strings would blank out ordinary text
            self.values.add(value)

    def __call__(self, text):
        for value in self.values:
            text = text.replace(value, "[secret removed]")
        text = self.PATTERNS[0].sub("[secret removed]", text)
        return self.PATTERNS[1].sub(r"\1[secret removed]", text)


REDACTOR = Redactor()


class JsonLines(logging.Formatter):
    def format(self, record):
        entry = {"at": now(), "level": record.levelname.lower(), "event": record.getMessage(), **getattr(record, "fields", {})}
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        # json.dumps escapes control characters, so outside text cannot forge log lines.
        return REDACTOR(json.dumps(entry, default=str))


def setup(folder=None, level=logging.INFO):
    log.setLevel(level)
    log.propagate = False
    log.handlers.clear()
    _security.handlers.clear()
    console = logging.StreamHandler()
    console.setFormatter(JsonLines())
    log.addHandler(console)
    if folder:
        os.makedirs(folder, exist_ok=True)
        file = logging.handlers.RotatingFileHandler(os.path.join(folder, "security.jsonl"), maxBytes=20_000_000, backupCount=5)
        file.setFormatter(JsonLines())
        _security.addHandler(file)


def event(name, level=logging.INFO, **fields):
    log.log(level, name, extra={"fields": fields})


def security_event(name, **fields):
    _security.warning(name, extra={"fields": {"category": "security", **fields}})
