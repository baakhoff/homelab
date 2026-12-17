"""Operator-only collection over a trusted loopback tunnel (explicit opt-in)."""

import argparse
import getpass
from http.client import HTTPConnection, HTTPException
import json
import math
import re
import socket
import time
import warnings

from evaluate import SOURCES, Invalid, decode, fields, question, read_jsonl, reference, require

BODY_LIMIT = 256 * 1024
MAX_QUESTIONS = 200
SOCKET_TIMEOUT = 30
QUESTION_TIMEOUT = 60


def time_remaining(deadline):
    remaining = deadline - time.monotonic()
    require(remaining > 0, "question deadline exceeded")
    return remaining


class QuestionSocket(socket.socket):
    """Cap each real I/O operation, including reads hidden by HTTP buffering."""

    def __init__(self, deadline):
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self.deadline = deadline

    def arm_timeout(self):
        self.settimeout(min(SOCKET_TIMEOUT, time_remaining(self.deadline)))

    def connect(self, address):
        self.arm_timeout()
        return super().connect(address)

    def sendall(self, data, flags=0):
        self.arm_timeout()
        return super().sendall(data, flags)

    def recv_into(self, buffer, nbytes=0, flags=0):
        # socket.makefile() uses recv_into for each underlying read, even while
        # http.client is waiting on a complete header line, chunk or body.
        self.arm_timeout()
        return super().recv_into(buffer, nbytes, flags)


class LoopbackConnection(HTTPConnection):
    def __init__(self, port, deadline):
        super().__init__("127.0.0.1", port)
        self.deadline = deadline

    def connect(self):
        self.sock = QuestionSocket(self.deadline)
        self.sock.connect((self.host, self.port))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def collect(port, token, endpoint, sources, limit, query):
    started = time.monotonic()
    deadline = started + QUESTION_TIMEOUT
    body = json.dumps({"query": query, "sources": sources, "limit": limit}).encode("utf-8")
    client = LoopbackConnection(port, deadline)
    try:
        client.request("POST", f"/v1/{endpoint}", body=body, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json",
        })
        with client.getresponse() as reply:
            require(reply.status == 200, "request failed")
            media_type = reply.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            require(media_type == "application/json", "expected JSON response")
            length = reply.getheader("Content-Length")
            if length is not None:
                require(reply.getheader("Transfer-Encoding") is None and re.fullmatch(r"[0-9]{1,9}", length),
                        "invalid response length")
                length = int(length)
                require(length <= BODY_LIMIT, "response too large")
            raw = reply.read(BODY_LIMIT + 1)
            require(len(raw) <= BODY_LIMIT, "response too large")
            require(length is None or len(raw) == length, "incomplete response")
    finally:
        client.close()
    ms = (time.monotonic() - started) * 1000
    data = decode(raw.decode("utf-8"))
    fields(data, "hits")
    hits = data["hits"]
    require(isinstance(hits, list) and len(hits) <= limit, "invalid hit list")
    unique = {}
    previous = math.inf
    for hit in hits:
        fields(hit, "source", "id", "title", "text", "url", "updated_at", "score")
        ref = {key: hit[key] for key in ("source", "id")}
        identity = reference(ref)
        require(identity[0] in sources, "hit outside requested sources")
        require(all(isinstance(hit[key], str) for key in ("title", "text", "url", "updated_at")),
                "invalid hit metadata")
        score = hit["score"]
        require(type(score) in {int, float} and -math.inf < score < math.inf and score <= previous,
                "invalid ranked score")
        previous = score
        unique.setdefault(identity, ref)
    time_remaining(deadline)
    return ms, list(unique.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("questions")
    parser.add_argument("--allow-live", action="store_true")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--endpoint", choices=("search", "retrieve"), required=True)
    parser.add_argument("--sources", nargs="+", choices=sorted(SOURCES), required=True)
    parser.add_argument("--limit", type=int, choices=range(1, 11), default=10)
    args = parser.parse_args()
    try:
        require(args.allow_live, "collection requires --allow-live")
        require(1 <= args.port <= 65535, "invalid port")
        require(len(args.sources) == len(set(args.sources)), "duplicate source")
        questions = read_jsonl(args.questions, question)
        require(len(questions) <= MAX_QUESTIONS, "too many questions")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Knowledge bearer (input hidden): ")
        require(re.fullmatch(r"[A-Za-z0-9]{32,}", token), "invalid bearer format")
        rows = []
        for qid, query in sorted(questions.items()):
            ms, hits = collect(args.port, token, args.endpoint, args.sources, args.limit, query)
            rows.append(json.dumps({"qid": qid, "latency_ms": ms, "hits": hits}, allow_nan=False))
    except Invalid as exc:
        parser.exit(2, f"Collection refused: {exc}\n")
    except (OSError, HTTPException, UnicodeError, EOFError, getpass.GetPassWarning, KeyboardInterrupt):
        parser.exit(2, "Collection refused: terminal, input or request unavailable\n")
    print("\n".join(rows))


if __name__ == "__main__":
    main()
