"""Live source: English Wikipedia edits from Wikimedia EventStreams, through Kafka, Spark and Delta.

    live-ingest   EventStreams (HTTP) -> Kafka
    live-stream   Kafka -> Spark micro-batches -> Delta
    live-report   measured results -> evidence/live/

The recovery rules are the replay pipeline's:
  * Every Kafka record carries the stream position it came from. After any stop, ingestion reads the
    last record in Kafka and resumes from that position, so the outage is fetched rather than lost.
    Wikimedia keeps at least 7 days.
  * Resuming can repeat events. Bronze keeps every delivery; Silver keeps each event ID once.
  * Spark can re-run a batch after a crash. Appends carry the generation and batch ID, which Delta uses
    to skip a write it already has, and MERGE by event ID makes the rest repeatable.
  * An event much older than the newest one already seen counts as late. It is applied and counted, never dropped.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from .common import DATA, ROOT, RUNTIME, atomic_json, now, read_json
from .stream import _delta_exists, _txn_append, append_jsonl, read_jsonl

STREAM = "https://stream.wikimedia.org/v2/stream/mediawiki.recentchange"
SITE = "en.wikipedia.org"
KINDS = ("edit", "new")
# A trial uses another name, so it cannot touch the 30-day run.
NAME = os.environ.get("MERIDIAN_LIVE_NAME", "enwiki")
TOPIC = f"meridian.live.{NAME}"
LAKE = DATA / "lake" / "live" / NAME
STATE = RUNTIME / "live" / NAME
EVIDENCE = ROOT / "evidence" / ("live" if NAME == "enwiki" else f"live-{NAME}")
LATE_AFTER = timedelta(minutes=10)
GAP = 300  # seconds without a finished batch that count as an incident
BUCKETS = [5, 10, 20, 30, 45, 60, 75, 90, 120, 180, 300, 600, 1800, 3600, 21600, 86400]
SCHEMA = ("id STRING, event_time STRING, received_at STRING, kind STRING, title STRING, namespace INT, bot BOOLEAN, "
          "old_length BIGINT, new_length BIGINT, revision BIGINT")


def bootstrap():
    return os.environ.get("MERIDIAN_KAFKA_BOOTSTRAP", "kafka:19092")


# ---------------------------------------------------------------- ingestion

def user_agent():
    """Wikimedia asks every client to say how its owner can be reached."""
    contact = os.environ.get("MERIDIAN_LIVE_CONTACT", "").strip()
    if not contact:
        raise SystemExit("Set MERIDIAN_LIVE_CONTACT to a public web page or address where Wikimedia can reach you.")
    return f"wiki-edit-stream-bot/1.0 ({contact}) python-urllib/3"


def frames(lines):
    """Yield (position, event) from a server-sent event stream."""
    position, data = None, []
    for line in lines:
        line = line.decode("utf-8").rstrip("\r\n")
        if line.startswith("id:"):
            position = line[3:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            try:
                yield position, json.loads("\n".join(data))
            except ValueError:
                yield position, None
            data = []


def select(event):
    """The fields kept from one event, or None if it is not an English Wikipedia edit."""
    if not event or event.get("meta", {}).get("domain") == "canary":
        return None
    if event.get("server_name") != SITE or event.get("type") not in KINDS:
        return None
    # The editor's name or address is personal data and is not needed, so it is never stored.
    return {"id": event["meta"]["id"], "event_time": event["meta"]["dt"], "kind": event["type"], "title": event.get("title"),
            "namespace": event.get("namespace"), "bot": event.get("bot"),
            "old_length": (event.get("length") or {}).get("old"), "new_length": (event.get("length") or {}).get("new"),
            "revision": (event.get("revision") or {}).get("new")}


def last_position():
    """Stream position of the newest record in Kafka."""
    from kafka import KafkaConsumer, TopicPartition
    consumer = KafkaConsumer(bootstrap_servers=bootstrap(), enable_auto_commit=False, consumer_timeout_ms=10000)
    try:
        part = TopicPartition(TOPIC, 0)
        if 0 not in (consumer.partitions_for_topic(TOPIC) or ()):
            return None
        consumer.assign([part])
        end = consumer.end_offsets([part])[part]
        if end <= consumer.beginning_offsets([part])[part]:
            return None
        consumer.seek(part, end - 1)
        record = next(iter(consumer), None)
        return dict(record.headers)["position"].decode() if record else None
    finally:
        consumer.close()


def ensure_topic():
    from kafka.admin import KafkaAdminClient, NewTopic
    from kafka.errors import TopicAlreadyExistsError
    admin = KafkaAdminClient(bootstrap_servers=bootstrap())
    try:
        admin.create_topics([NewTopic(TOPIC, 1, 1, topic_configs={"retention.ms": str(14 * 86400 * 1000)})])
    except TopicAlreadyExistsError:
        pass
    finally:
        admin.close()


def ingest(stop_after=None, opener=urllib.request.urlopen):
    from kafka import KafkaProducer
    STATE.mkdir(parents=True, exist_ok=True)
    agent = user_agent()
    ensure_topic()
    position, started = last_position(), time.time()
    append_jsonl(STATE / "ingest.jsonl", {"at": now(), "event": "started", "resumed": position is not None})
    producer = KafkaProducer(bootstrap_servers=bootstrap(), acks="all", enable_idempotence=True, linger_ms=200)
    failures, wait, rejected = 0, 1, []
    while not stop_after or time.time() - started < stop_after:
        headers = {"User-Agent": agent, "Accept": "text/event-stream"}
        if position:
            headers["Last-Event-ID"] = position
        try:
            with opener(urllib.request.Request(STREAM, headers=headers), timeout=60) as response:
                beat = 0
                for position, event in frames(response):
                    kept = select(event)
                    if kept:
                        kept["received_at"] = now()
                        producer.send(TOPIC, key=kept["id"].encode(), value=json.dumps(kept).encode(),
                                      headers=[("position", (position or "").encode())]).add_errback(rejected.append)
                    if time.time() - beat > 10:
                        producer.flush(timeout=30)
                        if rejected:
                            # Stop, so that the restart resumes from the last record Kafka really holds.
                            raise RuntimeError(f"Kafka rejected {len(rejected)} records: {rejected[0]}")
                        beat, failures, wait = time.time(), 0, 1
                        atomic_json(STATE / "ingest.json", {"at": now(), "last_event_time": (event or {}).get("meta", {}).get("dt")})
                    if stop_after and time.time() - started >= stop_after:
                        break
        except (OSError, urllib.error.URLError) as error:
            # Wikimedia closes every connection after 15 minutes; only repeated failures are worth recording.
            failures += 1
            if failures > 1:
                append_jsonl(STATE / "ingest.jsonl", {"at": now(), "event": "connection_failed", "attempt": failures, "error": str(error)[:300]})
            time.sleep(wait)
            wait = min(wait * 2, 60)
    producer.flush()
    producer.close()


# ---------------------------------------------------------------- Spark

def recent(path, size=65536):
    """The last complete lines of a log that grows for 30 days."""
    if not path.exists():
        return []
    with path.open("rb") as log:
        log.seek(max(0, path.stat().st_size - size))
        lines = log.read().decode("utf-8").splitlines()
    return [json.loads(line) for line in (lines[1:] if path.stat().st_size > size else lines) if line.strip()]


def process(frame, batch_id):
    from delta.tables import DeltaTable
    from pyspark.sql import Window
    from pyspark.sql import functions as F
    spark, clock = frame.sparkSession, time.perf_counter()
    bronze = (frame.select(F.col("offset").alias("kafka_offset"), F.col("timestamp").alias("kafka_time"),
                           F.col("value").cast("string").alias("raw"))
              .withColumn("e", F.from_json("raw", SCHEMA)).select("kafka_offset", "kafka_time", "raw", "e.*")
              .withColumn("event_ts", F.to_timestamp("event_time")).withColumn("event_date", F.to_date("event_ts"))
              .withColumn("valid", F.col("id").isNotNull() & F.col("event_ts").isNotNull())
              .withColumn("batch_id", F.lit(batch_id))).persist()
    deliveries = bronze.count()
    if not deliveries:
        return
    _txn_append(bronze, LAKE / "bronze", "live", batch_id)
    prior = max((r["max_event_time"] for r in recent(STATE / "batches.jsonl") if r["batch_id"] < batch_id and r["max_event_time"]), default=None)

    first = Window.partitionBy("id").orderBy("kafka_offset")
    events = (bronze.filter("valid").withColumn("n", F.row_number().over(first)).filter("n = 1").drop("n", "raw", "valid")).persist()
    if _delta_exists(spark, LAKE / "silver"):
        dates = [r[0] for r in events.select("event_date").distinct().collect()]
        # Rows written by a failed earlier attempt at this same batch are not duplicates.
        known = (spark.read.format("delta").load(str(LAKE / "silver")).filter(F.col("event_date").isin(dates))
                 .filter(F.col("batch_id") != batch_id).select("id"))
        new = events.join(known, "id", "left_anti").persist()
        condition = "t.id = s.id AND t.event_date IN (" + ",".join(f"DATE'{d}'" for d in dates) + ")"
        (DeltaTable.forPath(spark, str(LAKE / "silver")).alias("t").merge(new.alias("s"), condition).whenNotMatchedInsertAll().execute())
    else:
        new = events
        new.write.format("delta").partitionBy("event_date").save(str(LAKE / "silver"))
    committed = datetime.now(timezone.utc)
    late_before = datetime.fromisoformat(prior) - LATE_AFTER if prior else None
    age = F.lit(committed.timestamp()) - F.col("event_ts").cast("double")
    edges = [0, *BUCKETS]
    row = new.agg(F.count("*").alias("new"), F.max("event_ts").alias("newest"),
                  F.sum((F.col("event_ts") < F.lit(late_before)).cast("int") if late_before else F.lit(0)).alias("late"),
                  *[F.sum(((age >= low) & (age < high)).cast("int")).alias(f"b{high}") for low, high in zip(edges, edges[1:])],
                  F.sum((age < 0).cast("int")).alias("early")).first()
    valid = bronze.filter("valid").count()
    newest = max([v for v in [row["newest"] and row["newest"].replace(tzinfo=timezone.utc).isoformat(), prior] if v], default=None)
    counts = {str(b): row[f"b{b}"] or 0 for b in BUCKETS}
    counts[str(BUCKETS[0])] += row["early"] or 0  # clocks can disagree by a moment
    append_jsonl(STATE / "batches.jsonl", {
        "batch_id": batch_id, "committed_at": committed.isoformat(), "deliveries": deliveries, "invalid": deliveries - valid,
        "new": row["new"], "duplicates": valid - row["new"], "late": row["late"] or 0, "max_event_time": newest,
        "latency": counts, "over_a_day": row["new"] - sum(counts.values()), "seconds": round(time.perf_counter() - clock, 2)})
    for cached in (bronze, events, new):
        cached.unpersist()


def compact(spark, day):
    from delta.tables import DeltaTable
    for name in ("silver", "bronze"):
        if _delta_exists(spark, LAKE / name):
            table = DeltaTable.forPath(spark, str(LAKE / name)).optimize()
            (table.where(f"event_date = DATE'{day}'") if name == "silver" else table).executeCompaction()
    append_jsonl(STATE / "maintenance.jsonl", {"at": now(), "compacted": str(day)})


def stream(stop_after=None, trigger="60 seconds"):
    from .pipeline import spark_session
    STATE.mkdir(parents=True, exist_ok=True)
    append_jsonl(STATE / "stream.jsonl", {"at": now(), "event": "started"})
    ensure_topic()
    spark = spark_session()
    spark.conf.set("spark.sql.session.timeZone", "UTC")
    source = (spark.readStream.format("kafka").option("kafka.bootstrap.servers", bootstrap()).option("subscribe", TOPIC)
              .option("startingOffsets", "earliest").option("maxOffsetsPerTrigger", 50000).option("failOnDataLoss", "true").load())
    query = (source.writeStream.foreachBatch(process).option("checkpointLocation", str(LAKE / "checkpoint"))
             .trigger(processingTime=trigger).start())
    started, today = time.time(), datetime.now(timezone.utc).date()
    while not query.awaitTermination(30):
        if stop_after and time.time() - started > stop_after:
            query.stop()
            break
        if datetime.now(timezone.utc).date() != today:
            compact(spark, today)
            today = datetime.now(timezone.utc).date()
    spark.stop()


# ---------------------------------------------------------------- report

def percentile(counts, share):
    """Upper edge of the latency bucket holding this share of events."""
    total, seen = sum(counts.values()), 0
    for bucket in BUCKETS:
        seen += counts[str(bucket)]
        if total and seen >= share * total:
            return bucket
    return None


def measure(batches, notes=(), until=None):
    """Totals, uptime and incidents from the batch log. A re-run batch replaces its earlier entry."""
    batches = sorted({b["batch_id"]: b for b in batches}.values(), key=lambda b: b["committed_at"])
    if not batches:
        return None
    times = [datetime.fromisoformat(b["committed_at"]) for b in batches]
    until = until or datetime.now(timezone.utc)
    known, incidents, down = {n["start"]: n for n in notes}, [], 0.0
    for before, after in zip(times, [*times[1:], until]):
        gap = (after - before).total_seconds()
        if gap > GAP:
            down += gap
            key = before.isoformat(timespec="seconds")
            note = known.get(key, {})
            incidents.append({"start": key, "end": after.isoformat(timespec="seconds") if after != until else None, "minutes": round(gap / 60, 1),
                              "cause": note.get("cause", "Not yet explained"), "fix": note.get("fix", "")})
    counts = {str(b): sum(x["latency"][str(b)] for x in batches) for b in BUCKETS}
    total = lambda name: sum(b[name] for b in batches)
    span = (until - times[0]).total_seconds()
    return {"measured_at": until.isoformat(timespec="seconds"), "started_at": times[0].isoformat(timespec="seconds"),
            "days": round(span / 86400, 2), "target_days": 30, "complete": span >= 30 * 86400,
            "events": total("new"), "deliveries": total("deliveries"), "duplicates": total("duplicates"), "late": total("late"),
            "invalid": total("invalid"), "batches": len(batches), "uptime": round(1 - down / span, 5) if span else None,
            "latency_seconds_at_most": {f"p{int(p * 100)}": percentile(counts, p) for p in (.5, .95, .99)},
            "latency_counts": counts, "incidents": incidents}


def report():
    notes = read_json(EVIDENCE / "incident-notes.json") if (EVIDENCE / "incident-notes.json").exists() else []
    result = measure(read_jsonl(STATE / "batches.jsonl"), notes)
    if not result:
        raise SystemExit("No live batch has finished yet.")
    atomic_json(EVIDENCE / "summary.json", result)
    print(json.dumps(result, indent=2))
    return result


def check():
    """Compare the log with the Delta tables: every delivery stored, every event stored once."""
    from pyspark.sql import functions as F

    from .pipeline import spark_session
    spark = spark_session()
    try:
        bronze = spark.read.format("delta").load(str(LAKE / "bronze"))
        silver = spark.read.format("delta").load(str(LAKE / "silver"))
        offsets = bronze.agg(F.count("*").alias("n"), F.countDistinct("kafka_offset").alias("d"), F.min("kafka_offset").alias("lo"),
                             F.max("kafka_offset").alias("hi")).first()
        ids = silver.agg(F.count("*").alias("n"), F.countDistinct("id").alias("d")).first()
        expected = bronze.filter("valid").select("id").distinct().count()
        result = {"checked_at": now(), "bronze_rows": offsets["n"], "missing_or_repeated_offsets": (offsets["hi"] - offsets["lo"] + 1 - offsets["d"]) + (offsets["n"] - offsets["d"]),
                  "silver_rows": ids["n"], "silver_repeated_ids": ids["n"] - ids["d"], "bronze_ids_missing_from_silver": expected - ids["d"]}
        result["passed"] = not (result["missing_or_repeated_offsets"] or result["silver_repeated_ids"] or result["bronze_ids_missing_from_silver"])
        atomic_json(EVIDENCE / "check.json", result)
        print(json.dumps(result, indent=2))
        return result
    finally:
        spark.stop()
