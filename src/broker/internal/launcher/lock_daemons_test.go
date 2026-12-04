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

// A lock spans every configured daemon: a start checks the one it is placed on, then each other one.
func TestLockIteratesDaemons(t *testing.T) {
	t.Run("held on the other daemon", lockHeldOnOtherDaemon)
	t.Run("other daemon unreachable", lockOtherDaemonUnreachable)
	t.Run("held at another remote address", lockHeldAtAnotherRemoteAddress)
}

// Every remote address is named remote: the start's own daemon is told apart by its endpoint.
func lockHeldAtAnotherRemoteAddress(t *testing.T) {
	holding, starting := newLockWorld(), newLockWorld()
	holding.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	h.Daemons = []Daemon{
		{Name: DaemonRemote, Endpoint: remoteEndpoint, Remote: true, Runner: h.Daemons[0].Runner},
		{Name: DaemonRemote, Endpoint: "ssh://u@ts", Remote: true, Runner: lockOnly(holding)},
		{Name: DaemonLocal, Endpoint: localEndpoint, Runner: lockOnly(newLockWorld())},
	}
	_, err := h.Start(context.Background(), lockedManifest(t, nil))
	e := protoErr(t, err)
	if e.Code != protocol.Busy || e.Holder == nil || e.Holder.Container != "ensemble-holder-1" || !strings.Contains(e.Message, "ssh://u@ts") {
		t.Fatalf("%+v %+v", e, e.Holder)
	}
	starting.assertFinal(t, 0)
}

func lockHeldOnOtherDaemon(t *testing.T) {
	for _, holderLocal := range []bool{true, false} {
		holding, starting := newLockWorld(), newLockWorld()
		holding.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
		h, _, _ := starting.host(t, "worker_1")
		h.Env = &fakeEnv{}
		started := h.Daemons[0].Runner
		var secrets []any
		if holderLocal {
			h = onTwo(h, started, lockOnly(holding))
		} else {
			h = onTwo(h, lockOnly(holding), started)
			secrets = []any{secret(miniPassword, "mini-password")}
		}
		_, err := h.Start(context.Background(), lockedManifest(t, secrets))
		e := protoErr(t, err)
		peer := remoteEndpoint
		if holderLocal {
			peer = localEndpoint
		}
		if e.Code != protocol.Busy || e.Holder == nil || e.Holder.Container != "ensemble-holder-1" || e.Holder.Owner != "holder" ||
			!strings.Contains(e.Message, peer) {
			t.Fatalf("holder on the local daemon %v: %+v %+v", holderLocal, e, e.Holder)
		}
		starting.assertFinal(t, 0)
	}
}

func lockOtherDaemonUnreachable(t *testing.T) {
	w := &world{labels: goodLabels()}
	h, local := startHost(w, &fakeCreds{})
	base := local.respond
	local.respond = func(args []string, stdin []byte) ([]byte, error) {
		if args[0] == "ps" && strings.HasPrefix(flag(args, "--filter"), "label="+lockLabel+"=") {
			return nil, nil
		}
		return base(args, stdin)
	}
	h.Env = &fakeEnv{}
	remote := &fakeDocker{respond: func([]string, []byte) ([]byte, error) { return nil, unreachableErr }}
	h = onTwo(h, remote, local)
	h.Home = t.TempDir()
	_, err := h.Start(context.Background(), lockedManifest(t, []any{secret(miniPassword, "mini-password")}))
	e := protoErr(t, err)
	if e.Code != protocol.DockerUnreachable || !strings.Contains(e.Message, remoteEndpoint) {
		t.Fatalf("%+v", e)
	}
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

// scopedManifest is lockedManifest with lock_scope daemon: its environment pins the start's daemon.
func scopedManifest(t *testing.T) string {
	return editedManifest(t, func(f map[string]any) {
		f["name"], f["workspace"], f["lock"], f["lock_owner"] = "worker_1", "ensemble-ws-worker_1", "dummy", "worker_1"
		f["claude_dir"] = ClientHomes + "/claude"
		f["lock_scope"] = "daemon"
	})
}

// A lock scoped to the start's daemon asks only it: another daemon is neither asked nor needed.
func TestScopedLockAsksOnlyItsDaemon(t *testing.T) {
	t.Run("other daemon unreachable", scopedOtherDaemonUnreachable)
	t.Run("held on the other daemon", scopedHeldOnOtherDaemon)
	t.Run("held on its own daemon", scopedHeldOnItsDaemon)
	t.Run("its own daemon unreachable", scopedOwnDaemonUnreachable)
}

func scopedOtherDaemonUnreachable(t *testing.T) {
	starting := newLockWorld()
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	other := &fakeDocker{respond: func([]string, []byte) ([]byte, error) { return nil, unreachableErr }}
	h = onTwo(h, other, h.Daemons[0].Runner)
	if _, err := h.Start(context.Background(), scopedManifest(t)); err != nil {
		t.Fatalf("start: %v", err)
	}
	assertNoLockQuery(t, other.calls)
	starting.assertFinal(t, 1)
}

func scopedHeldOnOtherDaemon(t *testing.T) {
	holding, starting := newLockWorld(), newLockWorld()
	holding.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	h = onTwo(h, lockOnly(holding), h.Daemons[0].Runner)
	if _, err := h.Start(context.Background(), scopedManifest(t)); err != nil {
		t.Fatalf("start: %v", err)
	}
	assertNoLockQuery(t, holding.calls)
	starting.assertFinal(t, 1)
}

func scopedHeldOnItsDaemon(t *testing.T) {
	starting := newLockWorld()
	starting.add("ensemble-holder-1", "running", map[string]string{lockLabel: "dummy", ownerLabel: "holder"})
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	h = onTwo(h, lockOnly(newLockWorld()), h.Daemons[0].Runner)
	_, err := h.Start(context.Background(), scopedManifest(t))
	e := protoErr(t, err)
	if e.Code != protocol.Busy || e.Holder == nil || e.Holder.Container != "ensemble-holder-1" {
		t.Fatalf("%+v %+v", e, e.Holder)
	}
	starting.assertFinal(t, 1)
}

func scopedOwnDaemonUnreachable(t *testing.T) {
	starting := newLockWorld()
	starting.fail = func(args []string) error {
		if args[0] == "ps" && strings.HasPrefix(flag(args, "--filter"), "label="+lockLabel+"=") {
			return unreachableErr
		}
		return nil
	}
	h, _, _ := starting.host(t, "worker_1")
	h.Env = &fakeEnv{}
	h = onTwo(h, lockOnly(newLockWorld()), h.Daemons[0].Runner)
	_, err := h.Start(context.Background(), scopedManifest(t))
	if e := protoErr(t, err); e.Code != protocol.DockerUnreachable {
		t.Fatalf("%+v", e)
	}
	starting.assertFinal(t, 0)
}

func assertNoLockQuery(t *testing.T, calls [][]string) {
	t.Helper()
	for _, c := range calls {
		if c[0] == "ps" && strings.HasPrefix(flag(c, "--filter"), "label="+lockLabel+"=") {
			t.Fatalf("asked another daemon for the lock: %q", calls)
		}
	}
}
