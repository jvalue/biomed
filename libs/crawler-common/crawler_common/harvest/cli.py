"""Command line interface for durable harvest operations."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from crawler_common.database.database import init_database
from crawler_common.s3.client import create_s3_client

from .config import HarvestConfig
from .queue import RabbitPublisher, RabbitWorker
from .service import HarvestService, check_schema, init_schema

logger = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m crawler_common.harvest.cli")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="create/version the independent harvest tables")

    def plan_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--source-base-url")
        command.add_argument("--max-file-bytes", type=int)
        command.add_argument("--max-total-bytes", type=int)
        command.add_argument("--output")

    plan_options(sub.add_parser("plan", help="discover and persist an immutable plan"))
    run = sub.add_parser("run", help="plan if needed, dispatch, and wait for workers")
    plan_options(run)
    run.add_argument(
        "--run-id", help="use an existing planned run; blank means create one"
    )
    run.add_argument(
        "--wait-seconds",
        type=float,
        help="return after this many seconds if unfinished",
    )

    resume = sub.add_parser(
        "resume", help="reset failed/stale work, dispatch, and wait"
    )
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--output")
    resume.add_argument("--wait-seconds", type=float)
    for command in (run, resume):
        command.add_argument(
            "--manifest-ref-output",
            type=Path,
            help="write the finalized S3 manifest reference as compact JSON",
        )

    status = sub.add_parser("status", help="print the persisted manifest/status")
    status.add_argument("--run-id", required=True)
    status.add_argument("--output")

    dispatch = sub.add_parser("dispatch", help="publish durable outbox messages")
    dispatch.add_argument("--once", action="store_true")
    dispatch.add_argument("--poll-seconds", type=float, default=1.0)

    worker = sub.add_parser("worker", help="consume download jobs with concurrency one")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--idle-timeout", type=float)
    worker.add_argument("--worker-id")
    return parser


def _config(args: argparse.Namespace) -> HarvestConfig:
    overrides = {
        "source_base_url": getattr(args, "source_base_url", None),
        "max_file_bytes": getattr(args, "max_file_bytes", None),
        "max_total_bytes": getattr(args, "max_total_bytes", None),
    }
    config = HarvestConfig.from_env(**overrides)
    if config.max_file_bytes <= 0 or config.max_total_bytes <= 0:
        raise ValueError("byte limits must be greater than zero")
    return config


def _s3(config: HarvestConfig) -> object:
    return create_s3_client(
        endpoint_url=config.s3_endpoint_url, timeout_seconds=config.request_timeout
    )  # type: ignore[arg-type]


def _rabbit_url(config: HarvestConfig) -> str:
    if not config.rabbitmq_url:
        raise ValueError("RABBITMQ_URL is required for this command")
    return config.rabbitmq_url


def _emit(
    service: HarvestService, run_id: str, output: str | None = None
) -> dict[str, object]:
    manifest = service.manifest(run_id)
    rendered = json.dumps(manifest, sort_keys=True)
    print(rendered)
    if output:
        Path(output).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return manifest


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    try:
        config = _config(args)
        engine = init_database(config.database_url)
        if args.command == "init-db":
            init_schema(engine)
            print(
                json.dumps(
                    {"schema_version": 1, "status": "initialized"}, sort_keys=True
                )
            )
            return 0
        check_schema(engine)

        if args.command == "plan":
            service = HarvestService(engine, config)
            run_id = service.plan()
            _emit(service, run_id, args.output)
            return 0
        if args.command in {"run", "resume"}:
            service = HarvestService(engine, config, s3_client=_s3(config))
            run_id = (args.run_id or "").strip()
            if args.command == "run" and not run_id:
                run_id = service.plan()
            with RabbitPublisher(_rabbit_url(config), config.queue_name) as publisher:
                state = service.coordinate(
                    run_id,
                    publisher,
                    resume_failed=args.command == "resume",
                    timeout=args.wait_seconds,
                )
            manifest = _emit(service, run_id, args.output)
            if state not in {"completed", "completed_with_skips"}:
                return 1
            if args.manifest_ref_output:
                args.manifest_ref_output.write_text(
                    json.dumps(manifest["manifest"]), encoding="utf-8"
                )
            return 0
        if args.command == "status":
            service = HarvestService(engine, config)
            _emit(service, args.run_id, args.output)
            return 0
        if args.command == "dispatch":
            service = HarvestService(engine, config)
            with RabbitPublisher(_rabbit_url(config), config.queue_name) as publisher:
                while True:
                    publisher.tick()
                    count = service.dispatch_ready(publisher)
                    print(json.dumps({"published": count}, sort_keys=True))
                    if args.once:
                        break
                    time.sleep(args.poll_seconds)
            return 0
        if args.command == "worker":
            service = HarvestService(engine, config, s3_client=_s3(config))
            with RabbitWorker(
                service,
                _rabbit_url(config),
                config.queue_name,
                worker_id=args.worker_id,
            ) as worker:
                count = worker.work(once=args.once, idle_timeout=args.idle_timeout)
            print(json.dumps({"processed": count}, sort_keys=True))
            return 0
    except (ValueError, KeyError, RuntimeError) as exc:
        logger.error("%s", exc)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
