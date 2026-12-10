# Private, encrypted access with Tailscale

After this, the Zoro server is reachable only from your own devices (PC, phone) over
Tailscale's encrypted network, at a real HTTPS address like
`https://zoro.<your-tailnet>.ts.net`. Port 8033 is closed to the internet.

Do the steps in order — the public port is closed **last**, after everything works.

## 1. Tailscale account (once)

1. Sign up at <https://login.tailscale.com> (free for personal use).
2. Admin console → **DNS**: make sure **MagicDNS** is on, then under
   **HTTPS Certificates** click **Enable HTTPS**.

## 2. Server (Hetzner)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --hostname=zoro          # open the printed link, sign in
sudo tailscale serve --bg 8033             # https://zoro.<tailnet>.ts.net -> 127.0.0.1:8033
tailscale serve status                     # shows the exact https:// address
```

`tailscale serve` gets and renews the HTTPS certificate itself and passes WebSockets
through. Do **not** run `tailscale funnel` — that would publish Zoro to the internet.

## 3. Your devices

- **PC:** install Tailscale from <https://tailscale.com/download>, sign in with the same
  account. Check: open `https://zoro.<tailnet>.ts.net/health` in a browser — it should
  show `{"ok":true,...}`.
- **Phone:** install **Tailscale** from the Play Store, sign in, turn it on (it runs as
  a VPN; keep it on — set its battery to *Unrestricted* too).

## 4. Point Zoro at the new address

- **Desktop app:** Settings → **Sign out**, then on the sign-in screen set
  **Server** to `https://zoro.<tailnet>.ts.net` and sign in.
- **Phone app:** Settings → **Sign out**; on the sign-in screen set **Server** to
  `zoro.<tailnet>.ts.net` (https is added) and sign in.

Try a task on each (e.g. "what's the weather in Hyderabad") before going on.

## 5. Close the public port (last)

Keep SSH open so you can't lock yourself out.

**Hetzner firewall** (Cloud Console → Firewalls, or Robot → Firewall for dedicated):
remove the inbound rule for TCP **8033**. Keep 22 (SSH).

**On the server** (ufw) — run as one block:

```bash
sudo ufw allow 22/tcp                     # SSH — first, so you stay connected
sudo ufw allow in on tailscale0           # everything from your own devices
sudo ufw deny 8033/tcp
sudo ufw enable
sudo ufw status verbose
```

Optionally also make the backend listen only on the machine itself: in the pm2 start
command use `--host 127.0.0.1` instead of `--host 0.0.0.0`, then `pm2 restart`.

Check from a network **without** Tailscale (e.g. phone on mobile data with Tailscale
off): `http://37.27.53.14:8033/health` must no longer load.

## Notes

- Each device needs Tailscale switched on to reach Zoro. If Zoro shows
  "Connecting…" / "Reconnecting…", check Tailscale first.
- Android allows only one VPN at a time: another VPN app turns Tailscale off.
- Later hardening: SSH only over Tailscale (`sudo ufw delete allow 22/tcp` after
  confirming `ssh <user>@zoro` works through Tailscale).
- Once everything uses the `ts.net` address, the phone app's plain-HTTP exception for
  `37.27.53.14` (res/xml/network_security_config.xml) can be removed.
