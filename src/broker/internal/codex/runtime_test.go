package codex

import (
	"context"
	"testing"
)

func TestExecuteReturnsTheChildsOutput(t *testing.T) {
	out, err := execute(context.Background(), command{path: "/bin/sh", args: []string{"-c", "echo ok"}})
	if err != nil || string(out) != "ok\n" {
		t.Fatalf("execute = %q, %v; want \"ok\\n\", nil", out, err)
	}
}
