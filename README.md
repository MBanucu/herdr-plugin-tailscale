# herdr-plugin-tailscale

A [herdr](https://github.com/herdrdev/herdr) transport plugin that adds a
[Tailscale](https://tailscale.com) peer as a herdr machine. It implements the
socket-only machines design: herdr core knows only sockets, and this plugin
owns the transport and its lifecycle.

Plugin id: `tailscale`. Machines it registers carry that id as their owning
plugin, so core can ask this plugin for health answers and notify it on
disable/remove.

## How it works

1. The `addmachine` action discovers the peer through
   `tailscale status --json` (or takes it from configuration, see below).
2. A small supervisor process forwards the peer's herdr socket pair — the API
   socket `herdr.sock` and the derived client socket `herdr-client.sock` —
   to a local socket pair at
   `~/.local/share/herdr/machines/<label>/herdr.sock` (plus
   `herdr-client.sock`), owner-only, with no network port.
3. The action registers the machine with core:
   `herdr machine add --socket ~/.local/share/herdr/machines/<label>/herdr.sock --label <label> --plugin tailscale`.
4. The supervisor restarts the bridge with exponential backoff (1 s doubling,
   capped at 30 s) whenever it drops. Re-invoking `addmachine` is the
   idempotent repair path. The `machine-health` action answers core with a
   one-line diagnosis when the machine is unreachable, and
   `machine-teardown` stops the bridge and removes the sockets when core
   disables or removes the machine.

### Why SSH over the tailnet

The bridge is OpenSSH unix-socket forwarding running inside the tailnet:

```bash
ssh -N \
  -L ~/.local/share/herdr/machines/nixos/herdr.sock:~/.config/herdr/herdr.sock \
  -L ~/.local/share/herdr/machines/nixos/herdr-client.sock:~/.config/herdr/herdr-client.sock \
  michael@nixos.example.ts.net
```

`tailscale nc` was considered and rejected: it carries TCP/UDP streams only,
so reaching a unix socket on the peer would require running an extra bridge
daemon on the peer. OpenSSH forwards unix sockets natively, and because the
SSH connection itself travels over the WireGuard tailnet, no port is exposed
outside the tailnet. SSH also provides the authentication; herdr core has no
transport or authentication of its own in the socket-only design.

### What must exist on the peer

- The peer is on your tailnet (`tailscale up`) and reachable.
- A herdr server is running there, serving its socket pair (by default at
  `~/.config/herdr/herdr.sock` and `~/.config/herdr/herdr-client.sock`).
- An SSH server accepts your login: OpenSSH with stream-local forwarding
  allowed (`AllowStreamLocalForwarding`, enabled by default), or
  [Tailscale SSH](https://tailscale.com/kb/1193/tailscale-ssh). Key-based
  auth is expected; the bridge runs `ssh` with `BatchMode=yes` so it never
  hangs on a password prompt. If your setup needs different SSH options
  (for example Tailscale SSH check mode), set
  `HERDR_TAILSCALE_SSH_OPTIONS` and they replace the BatchMode default.

Locally you need `tailscale`, `ssh`, and `python3` (standard library only).

## Install and use

```bash
herdr plugin install MBanucu/herdr-plugin-tailscale
herdr plugin action invoke tailscale.list-peers
herdr plugin action invoke tailscale.addmachine
herdr machine list
herdr machine status
herdr --machine nixos workspace list
```

Plugin actions receive no arguments from herdr, so `addmachine` reads its
configuration from the environment or from `config.json` in the plugin
config directory (`herdr plugin config-dir tailscale` prints the path):

```json
{
  "peer": "nixos",
  "user": "michael",
  "label": "nixos",
  "remote_socket": "~/.config/herdr/herdr.sock"
}
```

Environment variables override the config file, but note that plugin
actions are spawned by the herdr server, so the variables must be present in
the server process's environment; the config file is the reliable route for
action invocations. The variables are:
`HERDR_TAILSCALE_PEER`, `HERDR_TAILSCALE_USER`, `HERDR_TAILSCALE_LABEL`,
`HERDR_TAILSCALE_REMOTE_SOCKET`, and `HERDR_TAILSCALE_SSH_TARGET` (a full
`user@host` target that bypasses peer discovery). When no peer is configured
and exactly one tailnet peer is online, that peer is used; when several
exist, the action lists them and asks you to choose. When run directly, the
script also accepts flags: `bin/herdr-tailscale addmachine nixos --user michael`.

Removing or disabling the machine in herdr
(`herdr machine remove nixos`) fires the teardown hook, which stops the
supervisor and removes the local socket pair. Nothing is changed on the peer.

State lives under the plugin state directory: a `machines.json` registry, a
per-machine `<label>.status.json`, and a `<label>.log` supervisor log.

## Development and tests

```bash
python3 -m unittest discover -s tests -v
```

The tests use clearly labelled fake `tailscale`/`ssh`/`herdr` shims in
`tests/fake-bin/` and a throwaway echo socket pair standing in for a peer
herdr server. The shims provide no tunnel, encryption, or authentication;
they exist only so the plugin lifecycle (discovery, bridge, registration,
idempotent re-invoke, health, teardown) can be tested without a tailnet.
The end-to-end behaviour against a real herdr core — install via
`herdr plugin install`, `machine list`/`status`, `--machine` routing,
health annotation when the bridge is killed, and teardown on remove — was
verified in an isolated home directory with the same shims bridging to a
real isolated herdr server socket pair. A live tailnet peer was not part of
that test, so the real `tailscale status --json` shape and a real SSH
forward are exercised only through the documented formats.

## License

Apache-2.0, matching herdr.
