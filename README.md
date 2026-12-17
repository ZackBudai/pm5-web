# pm5-web

A web console for the Proxmark3 / Proxmark 5 that can be hosted on a server.
You open a web page on a phone or laptop, connect it to your Proxmark over
Bluetooth or USB, and run client commands from the page.

```
  Proxmark 5  <--BLE/USB-->  browser (Chrome/Edge)  <--HTTPS/WebSocket-->  server
                                                                          pm3 client + pm5_web
```

The server runs the normal [proxmark3](https://github.com/RfidResearchGroup/proxmark3)
client with no device attached. When the browser connects to the Proxmark, it
relays the device's bytes to the server over a WebSocket, and the client on the
server talks to the device through that link. Command output is streamed back
to every logged-in browser.

`pm5_web.py` is a client script (`script run pm5_web`) and uses only the Python
standard library.

## Deploy on Pterodactyl

The panel runs the prebuilt public image `ghcr.io/zackbudai/pm5-web:latest`
with the egg in this repo. Nothing is compiled on the server.

Steps 1 to 3 need a **panel admin** (the person who runs the panel). A
regular panel user can't import eggs or create servers. Step 4 onward you do
yourself in your server's page.

### 1. Import the egg (admin, once)

1. Download the egg:
   [`pterodactyl/egg-pm5-web.json`](https://raw.githubusercontent.com/ZackBudai/pm5-web/main/pterodactyl/egg-pm5-web.json)
   (right-click, **Save link as**).
2. In the panel go to **Admin > Nests**, open a nest (or create one called
   `pm5-web`), press **Import Egg**, choose the file, and press **Import**.

### 2. Create the server (admin)

In **Admin > Servers > Create New**:

| Field | Value |
| --- | --- |
| Server owner | the user who will use it |
| Nest / Egg | the nest from step 1 / **pm5-web** |
| Docker image | `ghcr.io/zackbudai/pm5-web:latest` (the only choice) |
| Default allocation | one free port. If a reverse proxy runs on the same machine (step 3A), use an allocation on `127.0.0.1` so the plain HTTP port isn't reachable from the internet. |
| Memory / Disk | 256 MB / 1024 MB |
| Password (startup variable) | anything for now, the user changes it in step 4 |

Press **Create Server**. The install step finishes in a few seconds, because
everything is already in the image.

An existing server can be switched instead: open it in **Admin > Servers**,
go to **Startup**, pick the pm5-web egg and image, tick **Skip egg install
script** if offered, and press **Save**. The old files stay in the server's
folder but aren't used.

### 3. Put HTTPS in front of it (admin)

Browsers only allow Bluetooth and USB access on HTTPS pages, so plain
`http://<node-ip>:<port>` loads but **Connect** won't work. Pick one.

**A. Reverse proxy on the node (recommended).** Point a domain, for example
`pm5.example.com`, at the node with a DNS A record, then add it to the
proxy. With Caddy, this is the whole config and the certificate is automatic:

```caddy
pm5.example.com {
	reverse_proxy 127.0.0.1:<port>
}
```

Use the node's IP instead of `127.0.0.1` if the allocation isn't on
loopback. For nginx, use the block in
[Reverse proxy requirements](#reverse-proxy-requirements). Leave the
server's **Behind HTTPS proxy** variable at `1`.

**B. No proxy, certificate in the server files.** Upload `fullchain.pem` and
`privkey.pem` for a domain that points at the node in the **Files** tab, for
example into a `certs/` folder. In **Startup**, set **TLS certificate** to
`certs/fullchain.pem`, **TLS key** to `certs/privkey.pem`, and **Behind HTTPS
proxy** to `0`. The page is then at `https://<domain>:<port>/`. You renew the
certificate yourself.

### 4. Set your password and start (you)

1. Open your server in the panel and go to **Startup**.
2. Set **Password** to a long random one, at least 6 characters, for example
   the output of `openssl rand -base64 18`. It saves when you click away.
3. Go to **Console** and press **Start**. When the console prints
   `pm5_web is running`, it's ready.

### 5. Connect the Proxmark

On the device the Proxmark is near (Chrome or Edge on Android, Windows,
macOS, Linux or ChromeOS; not iOS, Firefox or Safari):

1. For Bluetooth, pair the Proxmark in that device's Bluetooth settings first.
2. Open `https://pm5.example.com/` (or the address from 3B), log in with the
   password from step 4.
3. Press **Connect Bluetooth** or **Connect USB**, pick the Proxmark, then
   type commands such as `hw version` into the page.

### Day to day

- **Stop:** press **Stop** in the panel. It sends Ctrl-C, which shuts down
  cleanly.
- **Change the password:** edit it in **Startup**, then **Restart**. A
  restart logs everyone out.
- **Update to the newest version:** press **Restart**. The panel pulls
  `:latest` again when it recreates the container. If the version doesn't
  change, ask the admin to **Reinstall** the server.
- **Logs:** everything the server prints shows in **Console**.

### Troubleshooting

| What you see | Fix |
| --- | --- |
| Server won't start, console mentions the password | Set **Password** in **Startup** (6+ characters). |
| Install fails pulling the image | The node can't reach `ghcr.io`, or the image isn't public. |
| Page loads but **Connect** is missing or does nothing | You're on plain HTTP, or in a browser without Web Bluetooth / Web Serial. Use the HTTPS address in Chrome or Edge. |
| Login always fails behind a proxy | Check **Behind HTTPS proxy** is `1` and the proxy serves HTTPS. |
| Login says locked out | 5 wrong passwords lock that IP out for 5 minutes. Wait, or **Restart**. |

## Other ways to deploy

### Docker Compose

Needs Linux with Docker and the Compose plugin, a domain pointing to the
server, and ports 80 and 443 open (Caddy uses them for Let's Encrypt).

```sh
git clone https://github.com/ZackBudai/pm5-web.git
cd pm5-web
cp .env.example .env
nano .env                       # set PM5_DOMAIN and PM5_WEB_PASSWORD
docker compose up -d --build
```

The first build compiles the proxmark3 client, which takes a few minutes.
To skip the build and use the prebuilt image instead, add
`PM5_IMAGE=ghcr.io/zackbudai/pm5-web:latest` to `.env` and run
`docker compose pull pm5web && docker compose up -d`.
When it's done, open `https://<PM5_DOMAIN>/`, log in, and press
**Connect Bluetooth** or **Connect USB**.

Useful commands:

```sh
docker compose logs -f pm5web    # server log
docker compose restart pm5web    # restart after changing .env
docker compose down              # stop everything
```

#### Change the password

Edit `PM5_WEB_PASSWORD` in `.env`, then run `docker compose up -d`. A restart
also logs out every session.

#### Update the proxmark3 client

The client is built from `PM3_REF` in `.env`: a branch, tag or commit of
RfidResearchGroup/proxmark3, `master` by default. To pull a newer client:

```sh
git pull
docker compose build --no-cache pm5web
docker compose up -d
```

`cat /opt/proxmark3/VERSION` inside the container shows which commit it was
built from. Keep the Proxmark's firmware close to the client version.

### Reverse proxy requirements

For Docker Compose, leave out the `caddy` service and point your proxy at the
`pm5web` container on port 8765, or publish it on loopback only: add
`ports: ["127.0.0.1:8765:8765"]` to the `pm5web` service. Whatever runs the
server, the proxy has to:

- serve HTTPS, because browsers only allow Bluetooth and USB access on secure pages
- pass the `Host` header through unchanged
- allow WebSocket upgrades on `/api/link`
- not buffer `/api/events`, which is a Server-Sent Events stream
- set `X-Forwarded-For`, which the login lockout uses to tell clients apart

For nginx, that looks like this (on Pterodactyl, use the server's allocation
port instead of 8765):

```nginx
location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $http_connection;
    proxy_buffering off;
    proxy_read_timeout 1h;
}
```

### Private access with Tailscale instead

If the server is on a tailnet, you don't need a public domain. Remove the
`caddy` service, publish `127.0.0.1:8765:8765`, and run
`tailscale serve --bg 8765` on the host. Then open the host's
`https://<machine>.<tailnet>.ts.net/` from a device on the same tailnet.

### Without Docker

Build the client on the server
([Linux installation guide](https://github.com/RfidResearchGroup/proxmark3/blob/master/doc/md/Installation_Instructions/Linux-Installation-Instructions.md)):

```sh
sudo apt install build-essential pkg-config git python3-dev \
    libbz2-dev liblz4-dev zlib1g-dev libreadline-dev
sudo git clone https://github.com/RfidResearchGroup/proxmark3.git /opt/proxmark3
sudo make -C /opt/proxmark3 client -j PLATFORM=PM5 SKIPQT=1 SKIPBT=1 SKIPGD=1 FORCEPYTHON=1
sudo cp pm5_web.py /opt/proxmark3/client/pyscripts/
sudo useradd --create-home pm3
```

Then install `deploy/pm5-web.service`. Its header comments explain how to set
the password. The service listens on 127.0.0.1:8765, so put an HTTPS reverse
proxy in front of it as described above.

To try it by hand, run:

```sh
cd /opt/proxmark3/client
PM5_WEB_PASSWORD=... ./proxmark3 -c "script run pm5_web --remote --behind-proxy" </dev/null
```

### Running it locally with the Proxmark attached

On a computer that the Proxmark is plugged into, or paired with, you can skip
remote mode. Start the client connected to the device, then run:

```
pm3 --> script run pm5_web --host 0.0.0.0
```

This prints the LAN URL and a generated password. `script run pm5_web -h` lists
every option.

## Security

- **Anyone who logs in controls the Proxmark that is currently connected.**
  They can run any client command, including ones that write tags or change
  device settings. Use a long random password: `openssl rand -base64 18`.
- **All logged-in browsers share one console and one device link.**
- After 5 wrong passwords in a row, a client IP is locked out for 5 minutes.
  Sessions last 12 hours and are lost when the server restarts.
- Cookies are `HttpOnly`, `SameSite=Strict` and `Secure`. POSTs need a custom
  header and a matching `Origin`.
- Don't expose port 8765 directly. In the compose setup, only Caddy can reach it.

## Limitations

- The page's **Stop** button only works when the client runs in a Windows
  console. On a Linux server, a running command, such as a long `hf mf autopwn`,
  runs until it finishes.
- Run one device link at a time. A second **Connect** takes over the link.
- Bluetooth throughput is lower than USB, so large dumps take longer.

## License

GPL-3.0, the same as proxmark3. See [LICENSE](LICENSE).
