"""Badly behaved clients. The server must stay up and keep answering good ones. Usage: hostile.py PATH_TO_DURQ"""
import http.client, json, os, random, re, socket, struct, subprocess, sys, tempfile, threading, time

home = tempfile.TemporaryDirectory()
errors = open(home.name + "/stderr", "w+")
server = subprocess.Popen([sys.argv[1], "serve", "--dir", home.name + "/q", "--port", "0"], stderr=errors)
port = None
while port is None:
    assert server.poll() is None
    time.sleep(0.05)
    found = re.search(r"127\.0\.0\.1:(\d+)", open(errors.name).read())
    port = found and int(found[1])
rng = random.Random(1)
good = 0


def check(after):
    global good
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", "/queues/good/jobs", '{"payload":""}')
    r = c.getresponse()
    r.read()
    assert r.status == 201 and server.poll() is None, (after, r.status)
    good += 1


def raw(data, wait=0.3):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(wait)
    try:
        s.sendall(data)
        return s.recv(4096)
    except OSError:
        return b""
    finally:
        s.close()


post = b"POST /queues/a/jobs HTTP/1.1\r\nHost: localhost\r\n"
cases = {
    "nothing": b"", "garbage": os.urandom(4000), "zeros": bytes(70000), "no end": b"GET /" + b"a" * 100000,
    "many headers": b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n" + b"X: y\r\n" * 20000 + b"\r\n",
    "no host": b"GET /healthz HTTP/1.1\r\n\r\n", "two lengths": post + b"Content-Length: 2\r\nContent-Length: 9\r\n\r\n{}",
    "length and chunks": post + b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
    "negative length": post + b"Content-Length: -1\r\n\r\n", "huge length": post + b"Content-Length: 99999999999999999999\r\n\r\n",
    "bad chunk": post + b"Transfer-Encoding: chunked\r\n\r\nzz\r\n", "short body": post + b"Content-Length: 500\r\n\r\n{",
    "bad escape": b"GET /queues/%zz%00/stats HTTP/1.1\r\nHost: localhost\r\n\r\n", "bad utf8": b"GET /queues/%ff%fe/stats HTTP/1.1\r\nHost: localhost\r\n\r\n",
    "climb": b"GET /../../etc/passwd HTTP/1.1\r\nHost: localhost\r\n\r\n", "http 9": b"GET / HTTP/9.9\r\n\r\n",
}
for name, data in cases.items():
    raw(data)
    check(name)

bodies = ["[" * 100000, '{"payload":' + '{"a":' * 50000, '{"payload":1e999}', '{"payload":"\\ud800"}', '{"payload":null}', "null", "[]",
          '{"payload":"","max_attempts":-1}', '{"payload":"","max_attempts":4294967296}', '{"payload":"","run_at_ms":9223372036854775807}',
          '{"payload":"","run_at_ms":-9223372036854775808}', '{"payload":"","payload":""}', '{"payload":"","key":"\\u0000"}']
for body in bodies:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", "/queues/a/jobs", body)
    status = c.getresponse().status
    assert status in (201, 400), (body[:60], status)
    check(body[:60])
for path, body in [("/queues/good/lease", {"max": 2**64 - 1, "lease_ms": 2**64 - 1}), ("/queues/good/lease", {"max": 0, "lease_ms": 0}),
                   ("/jobs/18446744073709551615/ack", {"attempt": 4294967295}), ("/jobs/99999999999999999999/ack", {"attempt": 1}),
                   ("/jobs/1/nack", {"attempt": 1, "retry_ms": 2**64 - 1}), ("/jobs/1/retry", {"attempts": 4294967295})]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", path, json.dumps(body))
    assert c.getresponse().status < 500
    check(path)

# Mutated requests.
base = post + b'Content-Length: 30\r\n\r\n{"payload":"QUJD","key":"abcd"}'
for _ in range(1500):
    data = bytearray(base)
    for _ in range(rng.randrange(1, 6)):
        data[rng.randrange(len(data))] = rng.randrange(256)
    raw(bytes(data[:rng.randrange(1, len(data) + 1)]), 0.002)
check("mutations")

# Clients that hang up with a reset, mid-request and mid-answer.
for _ in range(300):
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(base[:rng.randrange(len(base))] if rng.random() < 0.5 else base)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.close()
check("resets")

# Hundreds of idle and half-finished connections must not keep others out.
idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(200)]
slow = [socket.create_connection(("127.0.0.1", port)) for _ in range(200)]
for s in slow:
    s.sendall(post + b"Content-Length: 500\r\n\r\n{")
began = time.time()
for _ in range(20):
    check("idle connections")
assert time.time() - began < 5
for s in idle + slow:
    s.close()
server.terminate()
assert server.wait(20) == 0, open(errors.name).read()
print(f"hostile: ok, {good} good requests answered in between")
