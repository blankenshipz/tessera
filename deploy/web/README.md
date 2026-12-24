# Web interface service

Runs the [Tessera web interface](../../docs/web-interface.md) on loopback, with `tailscale serve`
providing HTTPS to your own devices. Every path and host name below is a placeholder.

| File | Purpose |
| --- | --- |
| `tessera-web.service` | systemd unit (Linux) |

## Install

The control plane must already be running on `127.0.0.1:8765`.

1. Put a source checkout at `/opt/tessera/src` and an environment with Tessera's dependencies at
   `/opt/tessera/venv`. The checkout is required: the service reads its `web/` and `desktop/`
   directories, which the installed package does not contain. The service account needs read
   access only.
2. Create the account: `sudo useradd --system --no-create-home --shell /usr/sbin/nologin tessera-web`
3. Copy the unit to `/etc/systemd/system/` and set `--public-origin` to this machine's tailnet
   HTTPS name, exactly as the browser will show it.
4. Start it and publish it to the tailnet:

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now tessera-web.service
   sudo tailscale serve --bg http://127.0.0.1:8780
   tailscale serve status
   ```

5. Open the `https://` address on a phone and sign in.

Do not use `tailscale funnel`: it publishes the sign-in page to the whole internet.

## Operate

- **Refused configuration.** The service exits with status 2 and writes the reason to the journal
  (`journalctl -u tessera-web`). systemd does not restart it.
- **Restart.** Sessions are held in memory, so a restart signs everyone out. It changes nothing in
  the control plane.
- **Upgrade.** Files are read once at startup. Restart after updating the checkout.
- **Logs.** Requests are not logged. Credentials and session IDs are never written.
- **Sign everyone out.** Restart the service. To cut off a credential itself, revoke it in the
  control plane.
- **Remove.** Run `sudo tailscale serve reset` (this clears every `serve` entry on the machine),
  then disable the unit. The service keeps no state.
