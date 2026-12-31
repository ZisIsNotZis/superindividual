"""Run or inspect a single cognitive node."""

import argparse
import json
from pathlib import Path
from time import sleep

from .embedding import LocalEmbedding
from .model import ChatModel, PRIMARY, MODEL
import os
from .node import Node
from .node_context import time_bound


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=Path("trajectory.jsonl"))
    parser.add_argument("--entity", type=int, help="Internal handle for a legacy trajectory")
    parser.add_argument("--embedding-url", help="Local llama.cpp embeddings endpoint")
    commands = parser.add_subparsers(dest="command", required=True)

    send = commands.add_parser("send")
    send.add_argument("user", type=int)
    send.add_argument("text")
    send.add_argument("--occurred-at", help="ISO timestamp of the original utterance")
    send.add_argument("--session", type=int, help="Continue this user's existing conversation number")
    scope = send.add_mutually_exclusive_group()
    scope.add_argument("--share", dest="shared", action="store_true", default=None)
    scope.add_argument("--private", dest="shared", action="store_false")

    consent = commands.add_parser("consent")
    consent.add_argument("user", type=int)
    consent.add_argument("scope", choices=["shared", "private"])

    profile = commands.add_parser("profile")
    profile.add_argument("user", type=int)
    profile.add_argument("text", nargs="?")
    profile.add_argument("--fields-file", type=Path, help="JSON object with structured field records")

    inbox = commands.add_parser("inbox")
    inbox.add_argument("user", type=int)

    worker = commands.add_parser("work")
    worker.add_argument("--base-url", default=PRIMARY, choices=[PRIMARY])
    worker.add_argument("--model", default=MODEL, choices=[MODEL])
    worker.add_argument("--max-tokens", type=int)
    worker.add_argument("--once", action="store_true", help="Wait for and drain the pending quiet window")

    args = parser.parse_args()
    existing = args.log.is_file() and args.log.stat().st_size > 0
    node = Node(args.log, args.entity, version=None if existing else 3, single_context=not existing,
                encoder=LocalEmbedding(args.embedding_url) if args.embedding_url else None)
    try:
        if args.command == "send":
            occurred_at = time_bound(args.occurred_at, None)
            trace = node.enqueue(args.user, args.text, shared=args.shared, occurred_at=occurred_at, session=args.session)
            print(node.state().arrivals[trace].get("path", trace))
        elif args.command == "consent":
            node.consent(args.user, args.scope == "shared")
        elif args.command == "profile":
            if (args.text is None) == (args.fields_file is None):
                parser.error("Provide profile text or --fields-file")
            fields = json.loads(args.fields_file.read_text()) if args.fields_file else None
            node.profile(args.user, args.text or "", fields=fields)
        elif args.command == "inbox":
            deliveries = node.inbox(args.user)
            if node.version >= 3:
                deliveries = [{**{k: v for k, v in row.items() if k != "path"}, "trace": row["path"]}
                              for row in deliveries]
            print(json.dumps(deliveries, ensure_ascii=False))
        else:
            from .local_benchmark import SOURCE_GUIDANCE
            node.context_tokens = 262144
            node.source_archive = node.single_context
            if node.single_context:
                node.system_extra = SOURCE_GUIDANCE
            budget = args.max_tokens if args.max_tokens is not None else 8192
            model = ChatModel(os.environ["SUPERINDIVIDUAL_LOCAL_API_KEY"], model_name=args.model, base_url=args.base_url,
                              json_mode=False, max_tokens=budget, stream=node.version >= 2)
            while True:
                outcome = node.step(model)
                if outcome is not None:
                    traces = outcome["traces"]
                    if node.version >= 3:
                        traces = [node.state().arrivals[seq]["path"] for seq in traces]
                    print(json.dumps({
                        "traces": traces, "delivered": len(outcome["deliveries"]),
                        "rejected": outcome["rejected"],
                    }), flush=True)
                elif args.once and node.next_due() is None:
                    return
                else:
                    sleep(0.15)
    except ValueError as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
