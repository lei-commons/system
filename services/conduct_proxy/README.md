# conduct-policy egress gateway

The only way out to the internet for lei-commons jobs (constitution Article 2). It enforces the conduct rules in infrastructure, so they never depend on a model behaving. This directory is a protected path.

## How jobs use it

Send the request to `/fetch` and put the destination in `X-LC-Target`. Set `X-LC-Actor` to your component ID.

```
GET /fetch HTTP/1.1
X-LC-Target: https://api.gleif.org/api/v1/lei-records?page[size]=10
X-LC-Actor: job:ingest-gleif
```

It is not a `CONNECT` proxy, because a tunnel would hide everything but the host name. The gateway makes the outbound TLS connection itself, so it can see each request in full without an interception CA. Redirects come back to the caller, so every hop is checked as a new request.

## What it enforces

| Traffic | Hosts | Methods | Credentials | robots.txt | Pacing |
| --- | --- | --- | --- | --- | --- |
| crawler | any other public host | GET, HEAD | refused | yes | 1 req/s per host, or Crawl-delay if slower |
| registry | `registry_hosts` | GET, HEAD | refused | no: published for programmatic use | 1 req/s per host |
| owner-key | `owner_key_hosts` | GET, HEAD, POST | forwarded | no | 1 req/s per host |
| model | `model_hosts` | POST | forwarded | no | none: our own Vertex AI quota |
| sftp | `sftp_hosts` | GET (a file, or a listing for a path ending in `/`), HEAD | the login the owner entered on the admin page, read from Secret Manager; never in config, never the caller's | no: published for programmatic use | 1 req/s per host, one session at a time |

For all traffic:

- The profile comes from the target host, never from the caller.
- Owner-key hosts are refused until the owner has approved that source.
- IP-literal targets, non-standard ports and credentials in URLs are refused.
- Hosts resolving to any non-public address are refused (metadata server, VPC, loopback). The connection is pinned to the checked address, which blocks DNS rebinding.
- Login, sign-up and account paths are refused, after undoing encoding tricks. `BUILTIN_DENY_PATHS` is a floor that config cannot remove.
- Request and response headers are allow-listed, so cookies go neither way, and the user agent is always ours.
- When the system is not `running`, nothing leaves (503). If the control state cannot be read, nothing leaves.
- A config that would weaken Article 2 refuses to load, and the gateway will not start.

Every decision is one JSON line on stdout, for the security agent. Query strings and headers are never logged, because they can hold credentials.

## SFTP (`sftp_hosts`)

A few official sources publish their bulk files only over SFTP, with a login they give everyone on their own public download page (owner decisions 2026-12-24, Florida's Division of Corporations). The gateway makes the SFTP connection itself (`conduct_proxy/sftp.py`), so jobs still reach nothing but the gateway and never hold the login.

The login is never in a repository. The owner enters it on the admin page (Data sources, "Set credential", with IAP re-authentication and a fresh code, as Article 2.2 asks), and it is stored in Secret Manager as `source-credential-<id>` (`lc_core.credentials`). `sftp_hosts` names only which credential to use. When a session starts, the gateway reads the credential (cached for a minute), and only for a source the owner has approved.

- **No credential set:** the request is refused as `sftp-credential-missing`, and the job waits. The wait isn't counted as a failed trial day.
- **Login refused:** the gateway tries three times in all, 10 and 30 s apart, re-reading the credential each time, while it holds the host's turn. It then logs `sftp-login-refused` with the source and host, which emails the owner (`infra/terraform/alerts.tf`), and the host gets the usual 120 s pause after an error.
- **Any other failure:** the answer is `upstream-error`. Its reason names the step that failed, the seconds it took, the timeout in force and the last step that completed, for example `list failed after 300 s (timeout 300 s; last completed step: sftp open): TimeoutError`. The answer also carries these as `trace` (`step`, `seconds`, `timeout`, `lastStep`). The job's client (`lc_core.fetch.Denied.trace`) puts them in the job's `denied` event, so the daily status report shows them. The gateway's own log keeps the reason too (field `reason` on the `upstream-error` or `stream-failed` record), since a read that fails mid-file can only be cut. A login that times out is an `upstream-error` at the login step, not a refused login. A bare exception type is not a diagnosis (Florida, 2026-12-25).
- **Every step is traced:** each step of a session logs a small `sftp-step` event, whether it worked or not, with `step`, `ok`, `seconds`, `timeout`, the host and the job. The steps are connect, ssh handshake (with the server's SSH version string), host key (type and fingerprint), login (the methods the server `offered` and the `method` used), sftp open, list (`entries`), stat (`size`), open file and read (`bytes` so far and `mbPerSecond`, every `trace_every_mb` and at the end). A failed step adds `error` and `lastStep`. To learn the offered methods, the gateway first sends SSH's "none" request, as OpenSSH's client does. No event ever holds the username, the password or file contents.
- **Timeouts, per host in `sftp_hosts`:** `connect_timeout_s` (default 60, 5 to 300) bounds the TCP connection, the SSH banner and handshake and the login. `operation_timeout_s` (default 300, 30 to 1200) bounds opening the SFTP subsystem and each wait during a listing, a stat or a read. A slow but moving transfer is not cut. `trace_every_mb` (default 64, 1 to 1024) sets how often a read is traced. Both stay well under the gateway's request limit and the jobs' gateway client, which both allow an hour.

A job asks like this:

```
GET /fetch
X-LC-Target: sftp://sftp.floridados.gov/doc/quarterly/cor/
```

- Only hosts in `sftp_hosts`, on their configured port, under their listed directories. `..`, `.`, queries and credentials in the URL are refused.
- Read only. A path ending in `/` returns the directory listing as JSON (`name`, `size`, `mtime`, `dir`), a file path streams the file (`X-LC-Upstream-Length` carries its size, and a short transfer is cut), and HEAD returns the size. The client wrapper offers nothing but list, stat and open-for-reading.
- Paths are taken relative to the directory the login lands in.
- The connection is pinned to the checked public address. The server's host key is logged on every session (event `sftp-session`) and checked against `host_key_sha256` once that is set.
- Same pacing as registry hosts: one session at a time per host, then the pause. Every request is logged like any other, and the login never is.
- No network change is needed. The gateway's own network (`egress.tf`) leaves through Cloud NAT on any port, and the jobs' network stays sealed.

## Running

| Variable | Meaning |
| --- | --- |
| `LC_EGRESS_CONFIG` | Path to `egress-allowlist.yaml` |
| `LC_APPROVED_KEY_SOURCES` | Comma-separated source IDs the owner has approved; empty by default |
| `LC_CONTROL_STATE_URI` | Control state location, as in `lc_core.control` (needs `lc-core[gcp]` for `gs://`) |
| `PORT` | Listen port, default 8080 |

```bash
python -m conduct_proxy.server
```

## On Cloud Run

Jobs call the service's `run.app` URL over HTTPS, which private DNS routes through Google's private range. They prove who they are with an ID token, sent in **`X-Serverless-Authorization`**, not `Authorization`. The policy would treat `Authorization` as a credential meant for the target host. Health is at `/health`, because Cloud Run reserves `/healthz`.

`infra/terraform/network.tf` and `gateway.tf` provide the rest:

- **One instance.** Pacing and the robots cache are in memory, so `max_instance_count` is 1. A brief overlap is possible during a new deployment.
- **No other way out.** Jobs run on a VPC with no default route and a deny-all egress firewall. `conduct_proxy.egress_check` proves this from the inside; run it after any network change.
- **Caller authentication.** Only the listed service accounts can invoke the gateway. `X-LC-Actor` is still whatever the caller claims, so use it for logs only.

## Known limits

- **Google services are reachable directly.** Jobs need Google's private range to reach the gateway and Google APIs, and that range also serves other people's buckets and `run.app` services. Closing this needs VPC Service Controls, which needs organization-level access.
- **Large downloads.** Bodies go back chunked, because Cloud Run caps an unchunked HTTP/1 response at 32 MiB. Requests still time out after an hour, so a very large file on a slow host could fail.
