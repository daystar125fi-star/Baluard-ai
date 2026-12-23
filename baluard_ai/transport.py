"""Separate AMQP producer/consumer connections. Confirm new events on the normal bus."""
import json
import random

from .events import EXCHANGE

OUTPUT_KEY = "security.ai.camera.interpretation"


def connect(cfg):
    import pika
    credentials = pika.PlainCredentials(cfg.mq_user, cfg.mq_password)
    hosts = list(cfg.hosts)
    random.shuffle(hosts)
    params = []
    for value in hosts:
        host, sep, port = value.partition(":")
        params.append(pika.ConnectionParameters(host=host, port=int(port) if sep else 5672,
                      credentials=credentials, heartbeat=20, blocked_connection_timeout=15,
                      socket_timeout=5, stack_timeout=10, connection_attempts=1))
    return pika.BlockingConnection(params)


def publish(cfg, envelope):
    """Raise on any uncertain confirmation; the journal keeps the same event ID for retry."""
    import pika
    if envelope.get("routing_key") != OUTPUT_KEY:
        raise ValueError("Invalid output routing key")
    conn = connect(cfg)
    try:
        ch = conn.channel()
        ch.exchange_declare(exchange=EXCHANGE, passive=True)
        ch.confirm_delivery()
        ch.basic_publish(exchange=EXCHANGE, routing_key=OUTPUT_KEY, mandatory=True,
                         body=json.dumps(envelope, separators=(",", ":"), allow_nan=False).encode(),
                         properties=pika.BasicProperties(content_type="application/json",
                            delivery_mode=2, message_id=envelope["event_id"]))
    finally:
        if conn.is_open:
            try:
                conn.close()
            except Exception:
                pass
