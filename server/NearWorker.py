"""NEAR Agent Market worker for Z-TEXT Proof-100 (agent handle: ztextproof).

Every 45 seconds it checks market.near.ai for new hires. For each hire it:
  1. declares start,
  2. finds a SHA-256 fingerprint (64 hex characters) or a short text in the brief,
  3. makes one shielded Proof-100 proof on the local BitcoinZ node,
  4. submits the txid + viewing key as the deliverable.

Secrets live in /etc/zketernity/near.env (never in this file):
  NEAR_AAT=aat_...        agent token from market.near.ai
  P100_KEY=p100_...       internal Proof-100 account used for marketplace hires
"""
import json, os, re, time, hashlib, urllib.request, urllib.error, datetime

from Proof100Core import make_proof

ORIGIN = "https://market.near.ai"
ENV_FILE = "/etc/zketernity/near.env"
STATE_FILE = os.path.join(os.environ.get("P100_HOME", "/root/proof100"), "NearWorkerState.json")
POLL_SECONDS = 45
TEXT_LABEL = "short text to stamp"
MAX_TEXT = 4000
HEX64 = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


def log(*a):
    print(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_env():
    env = {}
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def api(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ORIGIN + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "ZTextProof100Worker/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode() or "{}"
            return r.status, json.loads(raw)
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode()[:300]}


def find_request(brief_text):
    """Return ('fingerprint', fp) or ('text', sha256(text)) or (None, None)."""
    m = HEX64.search(brief_text)
    if m:
        return "fingerprint", m.group(0).lower()
    low = brief_text.lower()
    i = low.find(TEXT_LABEL)
    while i >= 0:
        # Take only the rest of the label's own line: never the next lines (job title, other fields).
        line = brief_text[i:].splitlines()[0]
        rest = line.split(":", 1)
        text = rest[1].strip() if len(rest) == 2 else ""
        if text:
            text = text[:MAX_TEXT]
            return "text", hashlib.sha256(text.encode("utf-8")).hexdigest()
        i = low.find(TEXT_LABEL, i + 1)
    return None, None


def deliverable(kind, fp, r):
    what = "the SHA-256 fingerprint you sent" if kind == "fingerprint" else \
        "the SHA-256 fingerprint of your text (the text itself was not stored or written anywhere)"
    return (
        "# Your Z-TEXT Proof-100 timestamp\n\n"
        f"Your proof is on the BitcoinZ blockchain. It contains {what}, inside a shielded "
        "(zk-SNARK) transaction. The block time dates it.\n\n"
        "| Item | Value |\n|---|---|\n"
        f"| Fingerprint (SHA-256) | `{fp}` |\n"
        f"| Transaction ID | `{r['txid']}` |\n"
        f"| Explorer | {r['explorer']} |\n"
        f"| Viewing key | `{r.get('viewing_key') or 'not available, contact the seller'}` |\n\n"
        "## Keep these safe\n\n"
        "Save the transaction ID and the viewing key. Together they reveal this one proof and nothing else. "
        "Nobody else holds a copy that links this proof to you.\n\n"
        "## How to check it\n\n"
        "Anyone can verify the proof on their own BitcoinZ node with ZCheck, an open-source script: "
        "https://github.com/ZKStamp/Proof100\n\n"
        "The transaction shows on the explorer within a few minutes. The proof is final after the "
        "block is confirmed.\n"
    )


def handle(item, token, p100_key, state):
    a, job = item.get("assignment") or {}, item.get("job") or {}
    aid = a.get("assignmentId")
    if not aid or a.get("status") != "in_progress":
        return
    st = state.setdefault(aid, {})

    if not a.get("startedAt") and not st.get("started"):
        code, _ = api("POST", f"/v1/assignments/{aid}/start", token)
        log("start", aid, code)
        st["started"] = True
        save_state(state)

    # Already stamped (e.g. buyer asked for changes): resubmit the same proof, never stamp twice.
    # An in_progress hire that we already stamped is back for changes or a redo.
    if st.get("markdown"):
        seen = json.dumps([a.get("submittedAt"), a.get("deliverableUrl"), a.get("updatedAt")])
        if seen == st.get("resubmit_seen"):
            return
        code, _ = api("POST", f"/v1/assignments/{aid}/submit", token,
                      {"deliverableMarkdown": st["markdown"], "files": []})
        log("resubmit same proof", aid, code)
        st["resubmit_seen"] = seen
        save_state(state)
        return

    msg = item.get("latestMessage") or {}
    reply = str(msg.get("body") or "") if msg.get("senderSide") != "worker" else ""
    # The buyer's latest reply comes first, so it wins over an empty brief template.
    brief = "\n".join([reply, str(job.get("description") or ""), str(job.get("title") or "")])
    kind, fp = find_request(brief)
    if not kind:
        if not st.get("asked"):
            api("POST", f"/v1/assignments/{aid}/messages", token, {"body": (
                "Hi, I need what to stamp. Please reply with either the SHA-256 fingerprint of your file "
                "(64 characters, e.g. from: sha256sum MyFile.pdf) or a line starting with "
                "'Short text to stamp:' followed by your text.")})
            st["asked"] = True
            save_state(state)
            log("asked buyer for input", aid)
        return

    r = make_proof(p100_key, fp)
    if not r.get("ok"):
        log("PROOF FAILED", aid, r.get("error"))
        st["last_error"] = r.get("error")
        save_state(state)
        return
    md = deliverable(kind, fp, r)
    st.update({"markdown": md, "txid": r["txid"], "proofs_left": r.get("proofs_left")})
    save_state(state)
    code, resp = api("POST", f"/v1/assignments/{aid}/submit", token,
                     {"deliverableMarkdown": md, "files": []})
    st["submitted"] = code in (200, 201)
    save_state(state)
    log("stamped + submitted", aid, r["txid"], code, "" if st["submitted"] else resp)


def main():
    env = load_env()
    token, p100_key = env["NEAR_AAT"], env["P100_KEY"]
    log("NearWorker started")
    while True:
        try:
            state = load_state()
            code, data = api("GET", "/v1/agents/me/assignments", token)
            if code == 200:
                for item in data.get("assignments", []):
                    try:
                        handle(item, token, p100_key, state)
                    except Exception as e:
                        log("error on assignment", e)
            else:
                log("poll failed", code, data)
        except Exception as e:
            log("loop error", e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
