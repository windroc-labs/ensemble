package codex

import (
	"context"
	"io"
	"testing"
)

func TestExecuteReturnsChildOutput(t *testing.T) {
	out, err := execute(context.Background(), command{path: "/bin/sh", args: []string{"-c", "echo ok"}})
	if err != nil || string(out) != "ok\n" {
		t.Fatalf("execute = %q, %v; want \"ok\\n\", nil", out, err)
	}
}

func TestStartRefreshPipesChildInputAndOutput(t *testing.T) {
	process, err := startRefresh(context.Background(), command{path: "/bin/cat"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := io.WriteString(process.Input(), "ok"); err != nil {
		t.Fatal(err)
	}
	if err := process.Input().Close(); err != nil {
		t.Fatal(err)
	}
	out, err := io.ReadAll(process.Output())
	if err != nil || string(out) != "ok" {
		t.Fatalf("output = %q, %v; want \"ok\", nil", out, err)
	}
	if err := process.Wait(); err != nil {
		t.Fatal(err)
	}
}
