#!/usr/bin/env python3
"""Tests for scripts/token_tool.py and scripts/get_token.sh, with synthetic tokens and dummy credentials only.
A throwaway local HTTP server stands in for the login endpoint; no real service, token or password is involved.
Prints PASS or FAIL per case and never a token. Exit status 0 only if every case passes.

    python3 -I scripts/test_token_tools.py
"""
import base64, json, os, stat, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = f"{ROOT}/scripts/token_tool.py"
GET = f"{ROOT}/scripts/get_token.sh"
DUMMY_EMAIL, DUMMY_PW = "tester@example.invalid", "dummy-password-12345"
results = []


def b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def jwt(exp_offset=None, claims=None):
    c = dict(claims or {"user_id": 1})
    if exp_offset is not None:
        c["exp"] = int(time.time() + exp_offset)
    return f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64(c)}.c2lnbmF0dXJl"


def case(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))


def run(cmd, stdin=None, env=None):
    e = dict(os.environ); e.update(env or {})
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=e)


tmp = tempfile.mkdtemp(prefix="tokentest.")
secrets_seen = []


def leaks(*outs, extra=()):
    blob = "".join(outs)
    return [s for s in (DUMMY_EMAIL, DUMMY_PW, *secrets_seen, *extra) if s and s in blob]


# ---- token_tool.py check ---------------------------------------------------
def write_token_file(name, token, mode=0o600, raw=None):
    p = os.path.join(tmp, name)
    with open(p, "w") as fh:
        fh.write(raw if raw is not None else f"export BEARER_TOKEN='{token}'\n")
    os.chmod(p, mode)
    return p


t_ok = jwt(86400); secrets_seen.append(t_ok)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("ok", t_ok), "60"])
case("check: token valid for 1 day -> exit 0", r.returncode == 0 and "valid until" in r.stdout, r.stdout + r.stderr)
case("check: output has no token", not leaks(r.stdout, r.stderr))

t_30 = jwt(30 * 60); secrets_seen.append(t_30)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("t30", t_30), "60"])
case("check: 30 minutes left -> refuse (exit 5)", r.returncode == 5 and "expires in" in r.stderr, r.stderr)
case("check: refusal has no token", not leaks(r.stdout, r.stderr))

t_59 = jwt(59 * 60); secrets_seen.append(t_59)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("t59", t_59), "60"])
case("check: 59 minutes left -> refuse (exit 5)", r.returncode == 5, r.stderr)

t_61 = jwt(61 * 60); secrets_seen.append(t_61)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("t61", t_61), "60"])
case("check: 61 minutes left -> ok (exit 0)", r.returncode == 0, r.stderr)

t_exp = jwt(-10); secrets_seen.append(t_exp)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("expired", t_exp), "60"])
case("check: expired -> exit 5 'has expired'", r.returncode == 5 and "has expired" in r.stderr, r.stderr)

t_noexp = jwt(None); secrets_seen.append(t_noexp)
r = run([sys.executable, "-I", TOOL, "check", write_token_file("noexp", t_noexp), "60"])
case("check: no exp claim -> exit 6", r.returncode == 6 and "no exp" in r.stderr, r.stderr)

for name, raw in (("garbage", "export BEARER_TOKEN='not-a-jwt'\n"),
                  ("twolines", f"export BEARER_TOKEN='{t_ok}'\necho pwned\n"),
                  ("inject", f"export BEARER_TOKEN='{t_ok}'; echo pwned\n"),
                  ("empty", "")):
    r = run([sys.executable, "-I", TOOL, "check", write_token_file(name, None, raw=raw), "60"])
    case(f"check: malformed file ({name}) -> exit 6", r.returncode == 6 and not leaks(r.stdout, r.stderr), r.stderr)

r = run([sys.executable, "-I", TOOL, "check", os.path.join(tmp, "missing"), "60"])
case("check: missing file -> exit 6", r.returncode == 6, r.stderr)

r = run([sys.executable, "-I", TOOL, "check", write_token_file("open644", t_ok, mode=0o644), "60"])
case("check: group/other-readable file -> warning, still ok", r.returncode == 0 and "readable by other users" in r.stderr, r.stderr)

# ---- fake login server for get_token.sh -------------------------------------
STATE = {"mode": "ok", "access": jwt(86400, {"user_id": 7, "email": "x"})}
secrets_seen.append(STATE["access"])


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(n) or b"{}")
        STATE["last_body"] = body; STATE["last_path"] = self.path
        if self.path != "/user-management-service/api/users/login":
            self.send_response(404); self.end_headers(); return
        mode = STATE["mode"]
        if mode == "ok" and body.get("email") == DUMMY_EMAIL and body.get("password") == DUMMY_PW:
            out, code = {"status": "success", "tokens": {"refresh": "refresh-secret-xyz", "access": STATE["access"]}}, 200
        elif mode == "500":
            out, code = {"status": "error", "message": "boom"}, 500
        elif mode == "badjson":
            out, code = {"status": "success", "tokens": {"access": "nope"}}, 200
        else:
            out, code = {"status": "error", "message": "Invalid credentials"}, 400
        data = json.dumps(out).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


srv = HTTPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"
tokfile = os.path.join(tmp, "private", "token")
os.makedirs(os.path.dirname(tokfile))
env = {"KONG_BASE_URL": base, "TOKEN_FILE": tokfile, "TMPDIR": tmp}
secrets_seen.append("refresh-secret-xyz")

r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env=env)
case("get_token: success exit 0", r.returncode == 0, r.stdout + r.stderr)
case("get_token: prints only 'token saved to <path>, expires at <UTC>'",
     r.stdout.strip().startswith(f"token saved to {tokfile}, expires at ") and r.stdout.strip().endswith("UTC") and r.stdout.count("\n") == 1, r.stdout)
case("get_token: stdout/stderr contain no token, email, password or refresh token", not leaks(r.stdout, r.stderr), str(leaks(r.stdout, r.stderr)))
case("get_token: file mode is 600", stat.S_IMODE(os.stat(tokfile).st_mode) == 0o600, oct(os.stat(tokfile).st_mode))
content = open(tokfile).read()
case("get_token: exactly one line, export BEARER_TOKEN='<access token>'", content == f"export BEARER_TOKEN='{STATE['access']}'\n")
case("get_token: refresh token is not stored", "refresh-secret-xyz" not in content)
case("get_token: posted to the right path with email/password", STATE.get("last_path") == "/user-management-service/api/users/login" and STATE["last_body"] == {"email": DUMMY_EMAIL, "password": DUMMY_PW})
case("get_token: no temp files left behind",
     [f for f in os.listdir(tmp) if f.startswith("fincube-login")] == [] and [f for f in os.listdir(os.path.dirname(tokfile)) if ".tmp" in f] == [])
r2 = run([sys.executable, "-I", TOOL, "check", tokfile, "60"])
case("get_token -> check round trip is valid", r2.returncode == 0, r2.stderr)

# the saved file works when sourced and exports the variable
r3 = run(["bash", "-c", f"source '{tokfile}' && export BEARER_TOKEN && sh -c 'echo ${{#BEARER_TOKEN}}'"])
case("sourcing the file exports the token (length check only)", r3.stdout.strip() == str(len(STATE["access"])), r3.stdout)

# failures leave an existing file untouched
before = open(tokfile).read()
STATE["mode"] = "bad"
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\nwrong-password-1\n", env=env)
case("get_token: HTTP 400 -> clear error with status, exit 1", r.returncode == 1 and "HTTP 400" in r.stderr and not leaks(r.stdout, r.stderr, extra=["wrong-password-1"]), r.stderr)
case("get_token: failed login leaves the old token file unchanged", open(tokfile).read() == before)
STATE["mode"] = "500"
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env=env)
case("get_token: HTTP 500 -> error with status", r.returncode == 1 and "HTTP 500" in r.stderr and not leaks(r.stdout, r.stderr), r.stderr)
STATE["mode"] = "badjson"
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env=env)
case("get_token: 200 without a JWT access token -> error, file unchanged", r.returncode != 0 and open(tokfile).read() == before, r.stderr)
STATE["mode"] = "ok"
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env={**env, "KONG_BASE_URL": "http://127.0.0.1:1"})
case("get_token: Kong unreachable -> clear error, exit 1", r.returncode == 1 and "could not reach" in r.stderr and not leaks(r.stdout, r.stderr), r.stderr)
r = run(["bash", GET, "--stdin"], stdin="\n\n", env=env)
case("get_token: empty email/password -> refused, nothing sent", r.returncode == 2, r.stderr)
r = run(["bash", GET], stdin="", env=env)
case("get_token: no terminal and no --stdin -> refused", r.returncode == 2 and "terminal" in r.stderr, r.stderr)
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env={**env, "TOKEN_FILE": f"{ROOT}/leaked_token"})
case("get_token: path inside a git repository -> refused", r.returncode == 2 and "refusing" in r.stderr and not os.path.exists(f"{ROOT}/leaked_token"), r.stderr)
r = run(["bash", GET, "--stdin"], stdin=f"{DUMMY_EMAIL}\n{DUMMY_PW}\n", env={**env, "TOKEN_FILE": os.path.join(tmp, "nodir", "t")})
case("get_token: missing target folder -> refused", r.returncode == 2, r.stderr)

srv.shutdown()
import shutil; shutil.rmtree(tmp, ignore_errors=True)
print(f"\n{sum(results)}/{len(results)} passed; temp folder deleted: {not os.path.exists(tmp)}")
sys.exit(0 if all(results) else 1)
