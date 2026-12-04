package launcher

import (
	"context"
	"ensemble/broker/internal/protocol"
	"errors"
	"strings"
	"testing"
)

// lockedManifest is worker_1's manifest with lock dummy, given secrets when not nil.
func lockedManifest(t *testing.T, secrets []any) string {
	return editedManifest(t, func(f map[string]any) {
		f["name"], f["workspace"], f["lock"], f["lock_owner"] = "worker_1", "ensemble-ws-worker_1", "dummy", "worker_1"
		f["claude_dir"] = ClientHomes + "/claude"
		if secrets != nil {
			withSecrets(secrets)(f)
		}
	})
}

// lockOnly is a daemon that answers only w's lock queries.
func lockOnly(w *lockWorld) *fakeDocker {
	return &fakeDocker{respond: func(args []string, _ []byte) ([]byte, error) {
		if out, err, handled := w.respond(args); handled {
			return out, err
		}
		return nil, errors.New("unexpected docker " + strings.Join(args, " "))
	}}
}

// assertNoLockQuery fails when d was asked about any lock.
func assertNoLockQuery(t *testing.T, d *fakeDocker) {
	t.Helper()
	for _, c := range d.calls {
		if c[0] == "ps" && strings.HasPrefix(flag(c, "--filter"), "label="+lockLabel+"=") {
			t.Fatalf("lock asked on a daemon the start does not run on: %q", d.calls)
		}
	}
}

// A lock is checked only on the daemon a start runs on: another configured daemon is never asked.
func TestLockChecksOnlyItsDaemon(t *testing.T) {
	t.Run("held on the other daemon", lockHeldOnOtherDaemon)
	t.Run("other daemon unreachable", lockOtherDaemonUnreachable)
	t.Run("held at another remote address", lockHeldAtAnotherRemoteAddress)
	t.Run("own daemon unreachable", lockOwnDaemonUnreachable)
}

// Every remote address is named remote: the start's own daemon is told apart by its endpoint.
func lockHeldAtAnotherRemoteAddress(t *testing.T) {
	holding, starting := newLockWorld(), newLockWorld()
	holding.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	other := lockOnly(holding)
	h.Daemons = []Daemon{
		{Name: DaemonRemote, Endpoint: remoteEndpoint, Remote: true, Runner: h.Daemons[0].Runner},
		{Name: DaemonRemote, Endpoint: "ssh://u@ts", Remote: true, Runner: other},
		{Name: DaemonLocal, Endpoint: localEndpoint, Runner: lockOnly(newLockWorld())},
	}
	if _, err := h.Start(context.Background(), lockedManifest(t, nil)); err != nil {
		t.Fatal(err)
	}
	assertNoLockQuery(t, other)
	starting.assertFinal(t, 1)
}

func lockHeldOnOtherDaemon(t *testing.T) {
	for _, holderLocal := range []bool{true, false} {
		holding, starting := newLockWorld(), newLockWorld()
		holding.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
		h, _, _ := starting.host(t, "worker_1")
		h.Env = &fakeEnv{}
		started, other := h.Daemons[0].Runner, lockOnly(holding)
		var secrets []any
		if holderLocal {
			h = onTwo(h, started, other)
		} else {
			h = onTwo(h, other, started)
			secrets = []any{secret(miniPassword, "mini-password")}
		}
		if _, err := h.Start(context.Background(), lockedManifest(t, secrets)); err != nil {
			t.Fatalf("holder on the local daemon %v: %v", holderLocal, err)
		}
		assertNoLockQuery(t, other)
		starting.assertFinal(t, 1)
	}
}

// A pinned local worker with a lock starts while the remote target is down.
func lockOtherDaemonUnreachable(t *testing.T) {
	starting := newLockWorld()
	h, _, local := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	remote := &fakeDocker{respond: func([]string, []byte) ([]byte, error) { return nil, unreachableErr }}
	h = onTwo(h, remote, local)
	if _, err := h.Start(context.Background(), lockedManifest(t, []any{secret(miniPassword, "mini-password")})); err != nil {
		t.Fatal(err)
	}
	if len(remote.calls) != 0 {
		t.Fatalf("the unreachable daemon was asked: %q", remote.calls)
	}
	starting.assertFinal(t, 1)
}

// The start's own daemon not answering the lock query still fails the start, before any container runs.
func lockOwnDaemonUnreachable(t *testing.T) {
	w := &world{labels: goodLabels()}
	h, local := startHost(w, &fakeCreds{})
	base := local.respond
	local.respond = func(args []string, stdin []byte) ([]byte, error) {
		if args[0] == "ps" && strings.HasPrefix(flag(args, "--filter"), "label="+lockLabel+"=") {
			return nil, unreachableErr
		}
		return base(args, stdin)
	}
	h.Env = &fakeEnv{}
	other := lockOnly(newLockWorld())
	h = onTwo(h, other, local)
	h.Home = t.TempDir()
	_, err := h.Start(context.Background(), lockedManifest(t, []any{secret(miniPassword, "mini-password")}))
	e := protoErr(t, err)
	if e.Code != protocol.DockerUnreachable || !strings.Contains(e.Message, unreachableErr.Endpoint) {
		t.Fatalf("%+v", e)
	}
	assertNoLockQuery(t, other)
	stateRemoved := false
	for _, c := range local.calls {
		if len(c) > 1 && c[0] == "run" && c[1] == "--detach" {
			t.Fatalf("started with the lock unknown: %q", local.calls)
		}
		stateRemoved = stateRemoved || strings.Join(c[:min(2, len(c))], " ") == "volume rm" && c[len(c)-1] == "ensemble-state-worker_1"
	}
	if !stateRemoved {
		t.Fatalf("the state volume this start created was kept: %q", local.calls)
	}
}
