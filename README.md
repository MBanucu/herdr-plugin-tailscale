# herdr-plugin-tailscale

A [herdr](https://github.com/herdrdev/herdr) transport plugin that adds a
[Tailscale](https://tailscale.com) peer as a herdr machine. It implements the
socket-only machines design: herdr core knows only sockets, and this plugin
owns the transport and its lifecycle.

Plugin id: `tailscale`. Machines it registers carry that id as their owning
plugin, so core can ask this plugin for health answers and notify it on
disable/remove.

## How it works

The plugin has two modes. The default SSH mode reaches a peer that accepts
inbound SSH connections inside the tailnet. The dial-out mode, described in
its own section below, covers a peer that accepts no inbound connections at
all, because in that mode the remote side dials out to this machine instead.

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

### Dial-out mode for peers that accept no inbound connections

Some peers cannot be reached inbound at all: they run no SSH server, they
are client-only tailnet nodes, and only their outbound connections work.
Dial-out mode reverses the direction of the bridge for exactly that case.
The plugin on the client machine serves the local socket pair itself, in
the same runtime directory as the SSH mode, and it listens for bridge
connections on a TCP port that is reachable over the tailnet. A small
helper, `bin/herdr-tailscale-dialout-helper` in this repository, runs on
the remote side, dials out to that listener, and splices every bridge
connection to the remote herdr API socket or client socket. The helper
keeps a small pool of idle authenticated connections ready for each of the
two sockets, so every connection that herdr core opens on the local pair
gets its own dedicated bridge connection, with ordinary TCP flow control
end to end and no multiplexing protocol in between. The helper reconnects
with exponential backoff whenever the listener or the network goes away,
and the health action reports whether the helper is currently connected
and when it last connected.

Authentication in dial-out mode is mandatory and cannot be switched off.
When `addmachine` first sets up a dial-out machine, it generates a shared
token with 256 bits of entropy, stores it owner-only in the plugin state
directory, and shows it exactly once so that you can carry it to the remote
side. The helper must present that token before the listener accepts a
bridge connection, and the listener compares it in constant time and
rejects a wrong or missing token. Re-invoking `addmachine` is the
idempotent repair path: it repairs the listener and the registration
without changing the token and without showing it again, while
`--rotate-token` generates and shows a fresh token and restarts the
listener so that the old token stops working. Removing or disabling the
machine stops the listener, removes the local sockets, and deletes the
stored token, so a later setup starts from a fresh secret.

The security warning matters, so it is stated plainly here. Access to a
herdr socket pair is full control of every pane on that machine, which
means that anyone who holds the token and can reach the listener has full
control of the remote herdr session. The listener must therefore stay
reachable only from the tailnet, and the plugin enforces that as far as it
can: by default it binds to this machine's own tailnet address, which it
reads from `tailscale status --json`, and it refuses wildcard binds such
as `0.0.0.0` outright. You should never forward the listener port from a
router, never bind it to a public interface, and never share the token
beyond the one remote helper that needs it. The token file on both sides
should be treated like a private key and kept owner-only.

The listener port defaults to 47831, because a fixed and documented port
makes the helper command predictable. You can choose a different port with
`--dialout-port`, with the `HERDR_TAILSCALE_DIALOUT_PORT` environment
variable, or with the `dialout_port` key in `config.json`, and each
dial-out machine on the same client needs its own port. Port 0 asks the
operating system for an ephemeral port, which `addmachine` then prints;
that is mainly useful for tests. The bind address can likewise be set with
`--dialout-bind`, `HERDR_TAILSCALE_DIALOUT_BIND`, or the `dialout_bind`
config key, and binding to `127.0.0.1` is the supported way to test the
whole path on one machine without a tailnet.

To set up a dial-out machine, first run `addmachine` in dial-out mode on
the client machine, either through the plugin action with the mode in
`config.json` or directly from a checkout of this repository:

```bash
bin/herdr-tailscale addmachine muse --mode dialout
```

The command registers the machine with herdr core, prints the listener
address, and shows the token once, together with the helper command to run
on the remote side. Store the token in an owner-only file on the remote
machine, make sure a herdr server is running there, and then start the
helper from a checkout of this repository on the remote side:

```bash
chmod 600 ~/.config/herdr/dialout-token
bin/herdr-tailscale-dialout-helper \
  --connect nixos.example.ts.net:47831 \
  --token-file ~/.config/herdr/dialout-token
```

The helper dials out to the listener over the tailnet, authenticates with
the token, and splices bridge connections to the remote herdr socket pair,
which defaults to `~/.config/herdr/herdr.sock` and its derived client
socket and can be overridden with `--api-socket` and `--client-socket`.
The token can also be supplied through the
`HERDR_TAILSCALE_DIALOUT_TOKEN` environment variable, although the
owner-only token file is the recommended route. A remote side that can
only reach the tailnet through an egress proxy can pass `--proxy` with an
HTTP CONNECT proxy URL, or set `HERDR_TAILSCALE_DIALOUT_PROXY`; the proxy
is opt-in so a stray `HTTPS_PROXY` never silently reroutes the bridge,
`PROXY_CONNECT_PORT` overrides the proxy port, and the proxy URL, which
may carry credentials, is never logged. The helper is a plain
Python 3 script with no dependencies beyond the standard library, and it
is meant to run under whatever supervision the remote side already has,
such as a systemd user service, a tmux or herdr pane, or a shell loop; it
logs its connection state to standard error, exits with an error if the
listener rejects its token, and otherwise keeps reconnecting on its own.
Once the helper has dialed in, `herdr machine status` reports the machine
as reachable and `herdr --machine muse workspace list` routes commands to
the remote server, exactly as in SSH mode.

For the plugin action route, the dial-out configuration in `config.json`
looks like this:

```json
{
  "mode": "dialout",
  "label": "muse"
}
```

When `addmachine` runs through the plugin action, the one-time token
appears in that action's output, which herdr keeps in the plugin log, so
the log entry should be treated as secret-bearing until the token is
rotated. The environment equivalents are `HERDR_TAILSCALE_MODE=dialout` and
`HERDR_TAILSCALE_LABEL`, together with the bind and port variables named
above, and the same caveat applies as in SSH mode: plugin actions are
spawned by the herdr server, so environment variables must be present in
the server process's environment, which makes the config file the reliable
route for action invocations.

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
per-machine `<label>.status.json`, and a `<label>.log` supervisor log. A
dial-out machine additionally keeps its token in an owner-only
`<label>.dialout-token` file there, which teardown deletes.

## Development and tests

```bash
python3 -m unittest discover -s tests -v
```

The tests use clearly labelled fake `tailscale`/`ssh`/`herdr` shims in
`tests/fake-bin/` and a throwaway echo socket pair standing in for a peer
herdr server. The dial-out tests in `tests/test_dialout.py` cover token
generation and constant-time comparison, listener acceptance and rejection
of bridge connections, splicing through the real helper on loopback, the
health state before, during, and after a helper connection, idempotent
re-invocation without re-showing the token, and teardown removing the
listener, the sockets, and the token. The shims provide no tunnel, encryption, or authentication;
they exist only so the plugin lifecycle (discovery, bridge, registration,
idempotent re-invoke, health, teardown) can be tested without a tailnet.
The end-to-end behaviour against a real herdr core — install via
`herdr plugin install`, `machine list`/`status`, `--machine` routing,
health annotation when the bridge is killed, and teardown on remove — was
verified in an isolated home directory with the same shims bridging to a
real isolated herdr server socket pair. A live tailnet peer was not part of
that test, so the real `tailscale status --json` shape and a real SSH
forward are exercised only through the documented formats.

The dial-out mode was verified the same way, side by side on one machine:
two isolated herdr servers in throwaway home directories, the plugin linked
into the client home, `addmachine` invoked through the plugin action with a
loopback listener, and the real helper dialing in against the second
server's socket pair. That proof covered `machine list` and `machine
status` before and after the helper connected, `--machine` workspace
routing that created a workspace on the remote server while the client
server stayed empty, the health annotation with the last-connected time
after the helper was killed, recovery when the helper reconnected, and
teardown on `machine remove` stopping the listener and deleting the
sockets and the token. What that proof does not cover is a real tailnet
hop: the listener was bound to loopback rather than to a tailnet address,
so binding to the address that `tailscale status --json` reports, reaching
it from another tailnet node, and any tailnet ACL behaviour remain
unproven until the mode is run between two real peers.

## License

Apache-2.0, matching herdr.
