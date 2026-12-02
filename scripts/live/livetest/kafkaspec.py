"""`setup: kafka:` -- topics a live case creates before its DDL and deploy, dropped at teardown."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = r"\$\{[A-Za-z_][A-Za-z0-9_]*\}"
# KafkaAdmin's own rule, [A-Za-z0-9._-]+, with ${TOKEN}s allowed anywhere.
TOPIC_RE = re.compile(rf"^(?:[A-Za-z0-9._\-]|{_TOKEN})+$")
TOPIC_RULE = "letters, digits, '.', '_', '-', or ${TOKEN}s"
_ENTRY_KEYS = frozenset({"topic", "partitions", "replication", "config"})


class KafkaSpecError(ValueError):
    pass


@dataclass(frozen=True)
class KafkaTopicSetup:
    """One `setup: kafka:` entry. `topic` carries ${TOKEN}s, rendered at run time."""
    topic: str
    partitions: int = 1
    replication: int = 1
    config: dict = field(default_factory=dict)   # topic config name -> value, both strings


def is_topic_name(text) -> bool:
    return isinstance(text, str) and bool(TOPIC_RE.match(text))


def _count(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise KafkaSpecError(f"{where} must be a whole number of at least 1, got {value!r}")
    return value


def normalize_kafka_setup(items, path) -> list:
    """The `setup.kafka` list: a list of KafkaTopicSetup. Raises KafkaSpecError naming `path` and
    the offending key."""
    if items is None:
        return []
    if not isinstance(items, list) or not items:
        raise KafkaSpecError(f"{path}: 'setup.kafka' must be a non-empty list of topic specs")
    out, seen = [], set()
    for i, item in enumerate(items):
        where = f"{path}: 'setup.kafka[{i}]'"
        if not isinstance(item, dict):
            raise KafkaSpecError(f"{where} must be a mapping, got {item!r}")
        unknown = sorted(set(item) - _ENTRY_KEYS)
        if unknown:
            raise KafkaSpecError(f"{where} has unknown key(s) {unknown} -- allowed: {sorted(_ENTRY_KEYS)}")
        topic = item.get("topic")
        if not is_topic_name(topic):
            raise KafkaSpecError(f"{where} needs 'topic' ({TOPIC_RULE}), got {topic!r}")
        # Created and deleted by name: without the run's ${TID} two parallel runs on one broker
        # would create, write and delete the same topic.
        if "${TID}" not in topic:
            raise KafkaSpecError(
                f"{where}.topic {topic!r} must contain ${{TID}}, so parallel runs do not share a topic")
        if topic in seen:
            raise KafkaSpecError(f"{where} names topic {topic!r} a second time")
        seen.add(topic)
        partitions = _count(item.get("partitions", 1), f"{where}.partitions")
        replication = _count(item.get("replication", 1), f"{where}.replication")
        config = item.get("config") if item.get("config") is not None else {}
        if not isinstance(config, dict):
            raise KafkaSpecError(f"{where}.config must be a mapping of topic config name to value")
        for name, value in config.items():
            if not isinstance(name, str) or not name or not isinstance(value, str):
                raise KafkaSpecError(
                    f"{where}.config: {name!r}: {value!r} -- names and values are strings; quote a number "
                    f"(retention.ms: \"-1\")")
        out.append(KafkaTopicSetup(topic=topic, partitions=partitions, replication=replication,
                                   config=dict(config)))
    return out
