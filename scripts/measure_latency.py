"""Measure time-to-first-token and total time on a running MH AI server.

Usage:
  python3 scripts/measure_latency.py --base https://mh-ai-dd2a.onrender.com \
      --token TOKEN --message "قول تمام وبس" --runs 3 --label after

Get a token for a throwaway account on the server:
  curl -s -X POST $BASE/api/auth/device -H "Content-Type: application/json" \
       -d '{"device":"perf"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])'

Prints, per run: connect time, headers (the first byte), the first delta, the
total, and how many delta events arrived. Use the same command before and after
a change and compare the medians it prints at the end.

"""
import argparse
import http.client
import json
import ssl
import sys
import time
import urllib.parse


def one_run(base, token, message, plain=False, conversation_id=None, history=None):
    u = urllib.parse.urlparse(base)
    if u.scheme == "http":
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=180)
    else:
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=180, context=ctx)
    path = "/api/chat" if plain else "/api/chat/stream"
    body = {"message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    if history:
        body["history"] = history
    payload = json.dumps(body, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token

    t0 = time.perf_counter()
    conn.connect()
    t_connect = time.perf_counter() - t0
    conn.request("POST", path, body=payload, headers=headers)
    resp = conn.getresponse()
    t_headers = time.perf_counter() - t0
    t_first = None
    t_last = t_headers
    deltas = 0
    chars = 0
    raw = b""
    if plain:
        raw = resp.read()
        t_last = time.perf_counter() - t0
    else:
        while True:
            line = resp.readline()
            if not line:
                break
            t_last = time.perf_counter() - t0
            raw += line
            if line.startswith(b"data:"):
                try:
                    ev = json.loads(line[5:].strip())
                except Exception:
                    continue
                if ev.get("delta"):
                    deltas += 1
                    chars += len(ev["delta"])
                    if t_first is None:
                        t_first = t_last
    conn.close()
    try:
        parsed = json.loads(raw) if plain else None
    except Exception:
        parsed = None
    return {
        "connect_s": round(t_connect, 3),
        "headers_s": round(t_headers, 3),
        "first_delta_s": round(t_first, 3) if t_first else None,
        "total_s": round(t_last, 3),
        "deltas": deltas,
        "chars": chars if not plain else (len(parsed.get("reply", "")) if parsed else 0),
        "status": resp.status,
        "reply_head": (parsed.get("reply", "")[:120] if parsed else None),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://mh-ai-dd2a.onrender.com")
    ap.add_argument("--token", default="")
    ap.add_argument("--message", default="قول تمام وبس")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--label", default="")
    ap.add_argument("--plain", action="store_true")
    ap.add_argument("--conversation-id", default=None)
    ap.add_argument("--history-file", default=None)
    args = ap.parse_args()
    history = None
    if args.history_file:
        history = json.load(open(args.history_file))
    rows = []
    for i in range(args.runs):
        try:
            r = one_run(args.base, args.token, args.message, args.plain,
                        args.conversation_id, history)
        except Exception as exc:
            r = {"error": str(exc)}
        r["run"] = i + 1
        rows.append(r)
        print(json.dumps(r, ensure_ascii=False), flush=True)
    ok = [r for r in rows if "error" not in r and r.get("first_delta_s")]
    if ok:
        import statistics as st
        print("\n%s  runs=%d  headers=%.2fs  first_token=%.2fs  total=%.2fs" % (
            args.label, len(ok),
            st.median([r["headers_s"] for r in ok]),
            st.median([r["first_delta_s"] for r in ok]),
            st.median([r["total_s"] for r in ok])))


if __name__ == "__main__":
    main()
