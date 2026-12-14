// Package greet greets.
package greet

import "example.com/demo/internal/util"

func Hello(s string) string { return "hello " + s + util.Name() }
