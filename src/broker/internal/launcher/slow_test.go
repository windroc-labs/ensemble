package launcher

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"ensemble/broker/internal/docker"
	"ensemble/broker/internal/protocol"
)

// deadlines records each call's context deadline by its first two arguments.
type deadlines struct {
	inner docker.Runner
	at    map[string]time.Time
}

func (r *deadlines) Run(ctx context.Context, args []string, stdin []byte) ([]byte, error) {
	if at, ok := ctx.Deadline(); ok {
		r.at[strings.Join(args[:2], " ")] = at
	}
	return r.inner.Run(ctx, args, stdin)
}

// scaledBy3 holds when the deadlines at factor 3 lie about 2*base past those at factor 1.
func scaledBy3(t *testing.T, one, three map[string]time.Time, base time.Duration) {
	t.Helper()
	if len(one) == 0 || len(one) != len(three) {
		t.Fatalf("calls %v %v", one, three)
	}
	for call, at := range one {
		if gap := three[call].Sub(at); gap < base*3/2 || gap > base*5/2 {
			t.Fatalf("%s: factor 3 waits %v longer", call, gap)
		}
	}
}

func TestWorkspaceCheckWaitsByTheNetworkSlowFactor(t *testing.T) {
	check := func(factor float64) map[string]time.Time {
		r := &deadlines{inner: clean().docker(), at: map[string]time.Time{}}
		if _, err := (Host{SlowFactor: factor}).WorkspaceRm(context.Background(), Daemon{Runner: r}, volume); err != nil {
			t.Fatal(err)
		}
		return map[string]time.Time{"run --rm": r.at["run --rm"]}
	}
	scaledBy3(t, check(1), check(3), checkTimeout)
}

func TestCleanupWaitsByTheNetworkSlowFactor(t *testing.T) {
	clean := func(factor float64) map[string]time.Time {
		r := &deadlines{inner: &fakeDocker{}, at: map[string]time.Time{}}
		h, d := Host{SlowFactor: factor}, Daemon{Runner: r}
		h.removeVolume(context.Background(), d, volume, &protocol.Error{})
		h.rollback(context.Background(), d, container, &protocol.Error{})
		return r.at
	}
	scaledBy3(t, clean(1), clean(3), cleanupTimeout)
}

func TestRunArgumentsCarryTheNetworkSlowFactor(t *testing.T) {
	h, d := startHost(&world{labels: goodLabels()}, &fakeCreds{})
	h.SlowFactor = 2.5
	if _, err := h.Start(context.Background(), validManifest(t)); err != nil {
		t.Fatal(err)
	}
	run := detached(d)
	if tail := run[len(run)-4:]; !slices.Equal(tail, []string{Guard, "--serve", "--network-slow-factor", "2.5"}) {
		t.Fatalf("%q", tail)
	}
}
