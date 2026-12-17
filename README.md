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

## Requirements

**Server**
- Linux with Docker and the Compose plugin (`docker compose version`).
- A domain or subdomain with a DNS A/AAAA record pointing to the server.
- Ports 80 and 443 reachable from the internet. Caddy uses them to get a
  Let's Encrypt certificate and to serve the page.

**Device you use it from**
- Chrome or Edge on Android, Windows, macOS, Linux or ChromeOS. Web Bluetooth
  and Web Serial don't exist on iOS, or in Firefox or Safari.
- For Bluetooth, pair the Proxmark with that device first, in its OS
  Bluetooth settings.

## Deploy (Docker)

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

### Change the password

Edit `PM5_WEB_PASSWORD` in `.env`, then run `docker compose up -d`. A restart
also logs out every session.

### Update the proxmark3 client

The client is built from `PM3_REF` in `.env`: a branch, tag or commit of
RfidResearchGroup/proxmark3, `master` by default. To pull a newer client:

```sh
git pull
docker compose build --no-cache pm5web
docker compose up -d
```

`cat /opt/proxmark3/VERSION` inside the container shows which commit it was
built from. Keep the Proxmark's firmware close to the client version.

### Already running a reverse proxy?

Leave out the `caddy` service and point your proxy at the `pm5web` container
on port 8765, or publish it on loopback only: add `ports: ["127.0.0.1:8765:8765"]`
to the `pm5web` service. The proxy has to:

- serve HTTPS, because browsers only allow Bluetooth and USB access on secure pages
- pass the `Host` header through unchanged
- allow WebSocket upgrades on `/api/link`
- not buffer `/api/events`, which is a Server-Sent Events stream
- set `X-Forwarded-For`, which the login lockout uses to tell clients apart

For nginx, that looks like this:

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

## Deploy on Pterodactyl

The repo includes an egg, `pterodactyl/egg-pm5-web.json`, that runs the
prebuilt image `ghcr.io/zackbudai/pm5-web:latest`. GitHub Actions builds that
image on every push to `main`.

**One-time setup by the panel admin**
1. Go to **Admin > Nests**, pick or create a nest, and use **Import Egg** with
   `egg-pm5-web.json`.
2. Create a server with the **pm5-web** egg. Give it one port allocation, about
   256 MB of RAM and 1 GB of disk, and assign it to your panel user.

**On your server in the panel**
1. Under **Startup**, set **Password** (at least 6 characters).
2. Press **Start**. The console prints `pm5_web is running` when it's ready.
3. Use **Stop** in the panel to shut it down. It sends Ctrl-C, which stops the
   server cleanly.

**HTTPS.** Browsers only allow Bluetooth and USB on HTTPS pages. Pick one:
- *Reverse proxy (recommended).* Point a domain at the node and proxy it to
  the server's allocation `<node-ip>:<port>`, as in
  [Already running a reverse proxy?](#already-running-a-reverse-proxy). Leave
  **Behind HTTPS proxy** at `1`.
- *Certificate in the server files.* Upload `fullchain.pem` and `privkey.pem`
  through the **Files** tab, for example into `certs/`. Set **TLS certificate**
  to `certs/fullchain.pem`, **TLS key** to `certs/privkey.pem`, and
  **Behind HTTPS proxy** to `0`. Then open `https://<domain>:<port>/`. The
  certificate must match the domain you use, and you renew it yourself.

**Updating.** Press **Restart**, or reinstall the server if the node keeps a
cached image. Wings pulls `:latest` again when the container is recreated.

The image has to be pullable without logging in. If this repo is private, open
the `pm5-web` package on GitHub, go to **Package settings**, and set its
visibility to **Public**.

## Without Docker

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

## Running it locally with the Proxmark attached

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
