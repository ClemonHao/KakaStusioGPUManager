import argparse
import logging
import time

from .config import Settings
from .db import check_schema, initialize
from .service import Service

log = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "api", "dispatcher", "notifier", "mock-worker", "gpu-agent"])
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = Settings.load()
    if args.command == "gpu-agent":
        import uvicorn
        from .gpu_agent import create_gpu_agent
        uvicorn.run(create_gpu_agent(settings), host=args.host, port=args.port)
        return
    service = Service(settings)
    if args.command == "init":
        initialize(service.engine)
        return
    check_schema(service.engine)
    if args.command == "api":
        import uvicorn
        from .api import create_app
        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return
    if args.command == "mock-worker" and (settings.backend != "mock" or not settings.mock_api_enabled):
        parser.error("mock-worker requires backend=mock and mock_api_enabled=true")
    if args.command == "dispatcher":
        from .queue import make_celery, publish_pending
        celery = make_celery(settings)
    try:
        while True:
            try:
                if args.command == "dispatcher":
                    service.recover()
                    publish_pending(service, celery)
                elif args.command == "notifier":
                    from .notifications import deliver_one
                    if deliver_one(service):
                        continue
                else:
                    service.tick_inline()
            except Exception:
                # Error type only: connection exceptions can embed secret-bearing URLs.
                log.error("Background step failed; persisted work will be retried")
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
