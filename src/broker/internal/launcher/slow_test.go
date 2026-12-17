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

// deadlines records, per call's first two arguments, how long its context had left.
type deadlines struct {
	inner docker.Runner
	left  map[string]time.Duration
}

func (r *deadlines) Run(ctx context.Context, args []string, stdin []byte) ([]byte, error) {
	if at, ok := ctx.Deadline(); ok {
		r.left[strings.Join(args[:2], " ")] = time.Until(at)
	}
	return r.inner.Run(ctx, args, stdin)
}

func scaledBy3(left, base time.Duration) bool { return left > 2*base && left <= 3*base }

func TestWorkspaceCheckWaitsByTheNetworkSlowFactor(t *testing.T) {
	r := &deadlines{inner: clean().docker(), left: map[string]time.Duration{}}
	if _, err := (Host{SlowFactor: 3}).WorkspaceRm(context.Background(), Daemon{Runner: r}, volume); err != nil {
		t.Fatal(err)
	}
	if left := r.left["run --rm"]; !scaledBy3(left, checkTimeout) {
		t.Fatalf("check had %v left", left)
	}
}

func TestCleanupWaitsByTheNetworkSlowFactor(t *testing.T) {
	r := &deadlines{inner: &fakeDocker{}, left: map[string]time.Duration{}}
	h, d := Host{SlowFactor: 3}, Daemon{Runner: r}
	h.removeVolume(context.Background(), d, volume, &protocol.Error{})
	h.rollback(context.Background(), d, container, &protocol.Error{})
	if len(r.left) < 2 {
		t.Fatalf("calls %v", r.left)
	}
	for call, left := range r.left {
		if !scaledBy3(left, cleanupTimeout) {
			t.Fatalf("%s had %v left", call, left)
		}
	}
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
