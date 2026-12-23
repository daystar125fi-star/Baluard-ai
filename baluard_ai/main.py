"""RabbitMQ consumer with heartbeats serviced during slow CPU inference."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import os
import random
import signal
import threading
import time

from .config import load
from .events import EXCHANGE, ROUTING_KEY, InvalidEvent, parse_event
from .services import ServiceError, model_ready
from .worker import Journal, process

LOG = logging.getLogger("baluard.ai")
STOP = threading.Event()
LOCK = threading.Lock()
COUNTERS = {}
CONNECTED = False
BUSY = False


def counted(outcome):
    with LOCK:
        COUNTERS[outcome] = COUNTERS.get(outcome, 0) + 1


class Health(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        with LOCK:
            if self.path == "/healthz":
                code = 200 if CONNECTED else 503
                data = b"ready\n" if CONNECTED else b"not ready\n"
            elif self.path == "/metrics":
                code = 200
                lines = [
                    "# TYPE baluard_ai_mq_connected gauge",
                    f"baluard_ai_mq_connected {int(CONNECTED)}",
                    "# TYPE baluard_ai_busy gauge",
                    f"baluard_ai_busy {int(BUSY)}",
                    "# TYPE baluard_ai_outcomes_total counter",
                    *[f'baluard_ai_outcomes_total{{outcome="{k}"}} {v}' for k, v in sorted(COUNTERS.items())],
                ]
                data = ("\n".join(lines) + "\n").encode()
            else:
                code, data = 404, b"not found\n"
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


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


def bind(channel, queue):
    # Fail if the existing topic exchange is absent; never create or change it.
    channel.exchange_declare(exchange=EXCHANGE, passive=True)
    # Loss-tolerant optional analytics. Drop oldest work rather than NACK the
    # listener's publisher confirm if this consumer is offline or saturated.
    channel.queue_declare(queue=queue, durable=True, arguments={
        "x-queue-type": "classic", "x-message-ttl": 300_000,
        "x-max-length": 100, "x-max-length-bytes": 2 * 1024 * 1024,
        "x-overflow": "drop-head", "x-single-active-consumer": True,
    })
    channel.queue_bind(exchange=EXCHANGE, queue=queue, routing_key=ROUTING_KEY)


def run(cfg, journal):
    global CONNECTED, BUSY
    # basic_consume (not basic_get) is necessary for single-active-consumer and QoS.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="inference") as pool:
        while not STOP.is_set():
            conn = None
            future = None
            try:
                model_ready(cfg)
                conn = connect(cfg)
                ch = conn.channel()
                bind(ch, cfg.queue)
                ch.basic_qos(prefetch_count=1)
                with LOCK:
                    CONNECTED = True
                LOG.info("Listening on dedicated AI queue")
                delivery = None

                def receive(channel, method, properties, body):
                    nonlocal future, delivery
                    global BUSY
                    if STOP.is_set():
                        channel.basic_nack(method.delivery_tag, requeue=True)
                        return
                    try:
                        event = parse_event(body, method.routing_key)
                    except InvalidEvent:
                        counted("invalid")
                        channel.basic_reject(method.delivery_tag, requeue=False)
                        return
                    delivery = (method.delivery_tag, event.event_id, time.monotonic())
                    future = pool.submit(process, cfg, journal, event)
                    with LOCK:
                        BUSY = True

                tag = ch.basic_consume(queue=cfg.queue, on_message_callback=receive, auto_ack=False)
                while not STOP.is_set() or future is not None:
                    # All channel operations stay on the AMQP thread.
                    conn.process_data_events(time_limit=.25)
                    if future is not None and future.done():
                        outcome = future.result()
                        delivery_tag, event_id, started = delivery
                        ch.basic_ack(delivery_tag)
                        counted(outcome)
                        if outcome not in ("filtered", "duplicate"):
                            LOG.info("event_id=%s outcome=%s elapsed_seconds=%.2f", event_id, outcome, time.monotonic()-started)
                        future, delivery = None, None
                        with LOCK:
                            BUSY = False
                ch.basic_cancel(tag)
            except Exception as exc:
                # The broker will redeliver any unacknowledged message on reconnect.
                # Avoid logging exception URLs, credentials or message contents.
                LOG.warning("Consumer reconnect (%s)", type(exc).__name__)
                counted("reconnect")
            finally:
                with LOCK:
                    CONNECTED = False
                if conn is not None and conn.is_open:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # If MQ failed during a job, let it commit before reconnecting.
                # The journal prevents re-running completed work after redelivery.
                if future is not None:
                    try:
                        future.result()
                    except Exception:
                        pass
                with LOCK:
                    BUSY = False
            STOP.wait(5)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Pika debug and exception messages may contain endpoint/credential information.
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    try:
        cfg = load(os.getenv("BALUARD_AI_CONFIG", "/configuration/ai.yaml"))
        if not cfg.snapshot_root.is_dir():
            raise ValueError("Snapshot directory missing")
        journal = Journal(cfg.journal)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        LOG.error("Startup configuration invalid (%s)", type(exc).__name__)
        raise SystemExit(2) from None
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    server = ThreadingHTTPServer(("0.0.0.0", 9105), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run(cfg, journal)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
