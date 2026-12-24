# Putting Leash behind HTTPS

On plain HTTP, anyone who can capture network traffic can copy a login and use
it. HTTPS stops that. Leash stays as it is; a small web server called Caddy runs
on the same machine, handles the encryption and passes requests on.

```
browser ──HTTPS 443──▶ Caddy ──▶ Leash (127.0.0.1:5000)
```

Allow about 30 minutes, at a quiet time: Leash restarts twice.

The examples use these. Replace them with your own:

| Example | Meaning |
|---|---|
| `leash.example.org` | the name people will type |
| `10.1.248.1` | the Leash server |
| `10.1.248.20` | the Q-SYS Core, or whatever else calls `/api/v1` |

## Before you start

**Sister apps on the same server.** Leash shares its login cookie with them. If
people open them at the same name or address as Leash, even on another port, move
them to HTTPS in the same session. Otherwise step 5 breaks signing in to them,
and a login captured from one of them still opens Leash. See
[Sister apps](#sister-apps).

**Q-SYS and other `/api/v1` callers.** They use `http://10.1.248.1:5000` today.
Step 6 keeps that address working for them alone.

## 1. Name

Ask whoever runs your DNS to point `leash.example.org` at the Leash server.

## 2. Certificate

**A. From IT (best).** Ask for a certificate for `leash.example.org` that your
computers already trust. You need the certificate, including any intermediates in
the same file, and its private key. Note when it expires: you replace it by hand.

**B. From Caddy.** Nothing to request, and it renews itself, but every computer,
phone and tablet that uses Leash must be told to trust it (step 4).

## 3. Caddy

Ubuntu 24.04 and Debian 12 or later:

```bash
sudo apt install caddy
```

On older systems, follow <https://caddyserver.com/docs/install>. If Apache or
nginx already runs on this server, ports 80 and 443 are taken: add Leash there
instead (see [nginx](#nginx)).

For A, put the files where Caddy can read them:

```bash
sudo install -o root -g caddy -m 640 leash.crt leash.key /etc/caddy/
```

Replace the contents of `/etc/caddy/Caddyfile` with this. For B, use
`tls internal` as the `tls` line.

<!-- caddy-main -->
```caddyfile
leash.example.org {
	tls /etc/caddy/leash.crt /etc/caddy/leash.key
	reverse_proxy 127.0.0.1:5000
}
```

```bash
sudo systemctl reload caddy
```

If the server has a firewall, open ports 80 and 443. With `ufw`:

```bash
sudo ufw allow 80,443/tcp
```

## 4. Trust and test

For B, copy this file to every device and install it as a trusted root
certificate. On a Windows domain, Group Policy can do that for all PCs.

```
/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt
```

Only hand out `root.crt`. The `root.key` next to it must never leave the server.

Open `https://leash.example.org` and sign in. There should be no certificate
warning. **Don't go on until this works**, and don't teach people to click past
a warning: that gives up the protection.

## 5. Close the unencrypted way in

Rewrite the service file, so that it reads its listen address from `.env`. This
restarts Leash. It replaces `/etc/systemd/system/leash.service`; if you edited
that by hand, change its `--bind` line yourself instead.

```bash
sudo bash ~/Leash/install.sh
```

Add to `~/Leash/.env`, with nothing after the values:

```
LEASH_BIND=127.0.0.1:5000
SESSION_COOKIE_SECURE=1
```

```bash
sudo systemctl restart leash
```

Everyone has to sign in again, at the new address. Update bookmarks.

## 6. Q-SYS

Skip this if nothing calls `/api/v1`. Add this to the end of
`/etc/caddy/Caddyfile`. List several callers with spaces between them.

<!-- caddy-qsys -->
```caddyfile
http://:5000 {
	bind 10.1.248.1
	@callers {
		remote_ip 10.1.248.20
		path /api/v1/*
	}
	handle @callers {
		reverse_proxy 127.0.0.1:5000
	}
	respond 403
}
```

```bash
sudo systemctl reload caddy
```

This part stays unencrypted, so the API key can be captured between the caller
and the server. Keep both on a network that users aren't on. Set the key too
(Settings → API Key, and `API_KEY` in the Q-SYS script), because through
`https://leash.example.org` anyone can reach `/api/v1`.

## 7. Check

From another computer, not the server:

```bash
curl -I http://leash.example.org
```

Expect a redirect to `https://`.

```bash
curl -m 5 http://10.1.248.1:5000/login
```

Expect a refused connection, or an empty 403 reply if you did step 6. A login
page means step 5 didn't take effect.

Then type a wrong password once and look at the log on the server:

```bash
sudo journalctl -u leash | grep "auth:" | tail -5
```

The line should show that computer's address, not `127.0.0.1`. Last, run a Q-SYS
command.

## Going back

Delete the two lines from `.env` and the step 6 block from the Caddyfile, then:

```bash
sudo systemctl reload caddy
```

```bash
sudo systemctl restart leash
```

`http://10.1.248.1:5000` works again.

## Sister apps

The simplest way to keep one login for all of them is the same name on another
port. For an app that listens on port 5001, add to the Caddyfile:

<!-- caddy-sister -->
```caddyfile
leash.example.org:8443 {
	tls /etc/caddy/leash.crt /etc/caddy/leash.key
	reverse_proxy 127.0.0.1:5001
}
```

People then open `https://leash.example.org:8443`. The app itself should also
listen on `127.0.0.1` only and mark its cookie Secure. How to set that, and
whether it needs its own change to see real client addresses, depends on the app.

With separate names instead (`leash.example.org`, `theater.example.org`), set
`SESSION_COOKIE_DOMAIN=.example.org` in Leash and the same in the other app.
Every site under that domain then receives the login cookie, so only do this
with a domain you control completely.

## Login limit

Leash allows 15 sign-in attempts a minute from each address. Behind a proxy it
takes the address from the `X-Forwarded-For` header, and only believes that
header from the proxy on this machine. If your proxy runs on another machine,
set `TRUSTED_PROXY_IPS` in `.env` to its address, set `LEASH_BIND` to an address
the proxy can reach, and firewall port 5000 so that only the proxy can connect.

## nginx

Needs certificate files (option A). Use this in place of step 3, as
`/etc/nginx/conf.d/leash.conf`:

<!-- nginx-main -->
```nginx
server {
    listen 80;
    server_name leash.example.org;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name leash.example.org;
    ssl_certificate     /etc/nginx/leash.crt;
    ssl_certificate_key /etc/nginx/leash.key;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 130s;
    }
}
```

And in place of step 6, at the end of the same file:

<!-- nginx-qsys -->
```nginx
server {
    listen 10.1.248.1:5000;

    location /api/v1/ {
        allow 10.1.248.20;
        deny all;
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header X-Forwarded-For $remote_addr;
    }
    location / { return 403; }
}
```

After each change:

```bash
sudo nginx -t && sudo systemctl restart nginx
```
